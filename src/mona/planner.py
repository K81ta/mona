"""Reconcile dataset declarations with locked members and their placements."""

from collections.abc import Mapping

from .models import (
    CATEGORIES,
    PLACEMENT_FIELDS,
    VERSION,
    SpecError,
    destination,
    file_destination,
    normalize_manifest,
    validate_lock,
)


def declarations(manifest):
    by_name = {
        name: (category, spec)
        for category in CATEGORIES
        for name, spec in manifest.get(category, {}).items()
    }
    return dict(sorted(by_name.items()))


def _value_change(field, before, after):
    old = repr(before[field]) if field in before else "(unset)"
    new = repr(after[field]) if field in after else "(unset)"
    return f"{field}: {old} -> {new}"


def declaration_differences(before_category, before_spec, after_category, after_spec):
    changes = []
    if before_category != after_category:
        changes.append(f"category: {before_category} -> {after_category}")
    for field in sorted(before_spec.keys() | after_spec.keys()):
        if before_spec.get(field) != after_spec.get(field):
            changes.append(_value_change(field, before_spec, after_spec))
    return changes


def lock_differences(manifest, lock, *, project=None):
    manifest = normalize_manifest(manifest, project=project)
    current = declarations(manifest)
    if lock is None:
        return ["missing mona.lock", *(f"{name}: missing from mona.lock" for name in current)]
    lock = validate_lock(lock, project=project)
    previous = lock["datasets"]
    differences = []
    if lock["directory"] != manifest["directory"]:
        differences.append(_value_change("directory", lock, manifest))
    for name in sorted(current.keys() | previous.keys()):
        if name not in previous:
            differences.append(f"{name}: missing from mona.lock")
        elif name not in current:
            differences.append(f"{name}: no longer declared in mona.toml")
        else:
            changes = declaration_differences(
                previous[name]["category"], previous[name]["spec"], *current[name],
            )
            differences.extend(f"{name}: {change}" for change in changes)
    return differences


def locked_matches(manifest, lock, *, project=None):
    return not lock_differences(manifest, lock, project=project)


def _selection(spec):
    return {key: value for key, value in spec.items() if key not in PLACEMENT_FIELDS}


def _dataset(directory, name, category, spec, selected):
    if not isinstance(selected, Mapping) or not isinstance(selected.get("files"), list):
        raise SpecError(f"{name}: resolution did not return a file list")
    records = selected["files"]
    if "out" in spec and len(records) != 1:
        raise SpecError(f"{name}: out requires one file, but the selection has {len(records)}")
    dataset = {"category": category, "spec": spec, "files": []}
    if category == "reference":
        dataset["resolved"] = selected.get("resolved")
    for record in records:
        if not isinstance(record, Mapping):
            raise SpecError(f"{name}: resolution returned an invalid file record")
        path = file_destination(directory, name, category, spec, record)
        if category == "local" and record.get("path") != path:
            raise SpecError(f"{name}: local file identity disagrees with its declared path")
        dataset["files"].append(dict(record, path=path))
    return dataset


def _archive_members(dataset):
    category = dataset["category"]
    if category == "reference":
        resolved = dataset["resolved"]
        distribution = (
            resolved["provider"],
            resolved.get("assembly"),
            resolved.get("release"),
            resolved.get("annotation"),
            resolved.get("distribution"),
        )
        if distribution[-1] is None:
            distribution += (resolved.get("species"), resolved.get("taxon"))
        return {(*distribution, file["member"]): file for file in dataset["files"]}
    return {
        (file["archive"], file["run"], dataset["spec"]["format"], file["member"]): file
        for file in dataset["files"]
    }


def _member_description(category, file, dataset):
    if category == "reads":
        details = [file["archive"], file["run"], dataset["spec"]["format"]]
    else:
        resolved = dataset["resolved"]
        details = [resolved[key] for key in ("provider", "assembly", "release", "annotation") if key in resolved]
    return f"{file['member']} ({', '.join(details)})"


def _refresh_archive(name, before, after):
    category = after["category"]
    old = _archive_members(before)
    new = _archive_members(after)
    messages = []
    for identity, file in old.items():
        if identity not in new:
            messages.append(f"{name}: removed archive member {_member_description(category, file, before)}")
    for identity, file in new.items():
        member = _member_description(category, file, after)
        if identity not in old:
            messages.append(f"{name}: added archive member {member}")
            continue
        previous = old[identity]
        published = ("size_bytes", "bsd_sum")
        evidence_changed = any(key in previous and key in file and previous[key] != file[key] for key in published)
        for key in published:
            if previous.get(key) != file.get(key):
                messages.append(f"{name}: {member}: {_value_change(key, previous, file)}")
        if "checksum" in file:
            if previous.get("checksum") != file["checksum"]:
                messages.append(f"{name}: {member}: {_value_change('checksum', previous, file)}")
        elif "checksum" in previous:
            if not evidence_changed:
                file["checksum"] = previous["checksum"]
            else:
                messages.append(f"{name}: {member}: content digest needs pinning")
    return messages


def plan(manifest, old_lock, resolve, refresh=(), *, project=None, report=None):
    """Return a consistent lock without transferring remote files or writing to disk.

    Resolve only changed selections, explicitly refreshed declarations and new names.
    The callback receives (category, name, spec) without placement fields and
    returns a mapping with files and, for reference datasets, resolved metadata.
    """
    manifest = normalize_manifest(manifest, project=project)
    directory = manifest["directory"]
    current = declarations(manifest)
    refresh = {refresh} if isinstance(refresh, str) else set(refresh)
    unknown = refresh - current.keys()
    if unknown:
        raise SpecError(f"unknown dataset(s) to refresh: {', '.join(sorted(unknown))}")
    previous = {} if old_lock is None else validate_lock(old_lock)["datasets"]
    entries = {}
    refreshed = []
    for name, (category, spec) in current.items():
        old = previous.get(name)
        selection = _selection(spec)
        same_selection = old is not None and old["category"] == category and _selection(old["spec"]) == selection
        if same_selection and name not in refresh:
            selected = old
        else:
            selected = resolve(category, name, selection)
        entries[name] = _dataset(directory, name, category, spec, selected)
        if name in refresh and old is not None and old["category"] == category and category in ("reference", "reads"):
            refreshed.append(name)
    result = validate_lock({"lock_version": VERSION, "directory": directory, "datasets": entries}, project=project)
    messages = []
    for name in refreshed:
        messages.extend(_refresh_archive(name, previous[name], result["datasets"][name]))
    if report is not None:
        for message in messages:
            report(message)
    return result


def summarize(lock, only=None):
    """Compute the registration rows exclusively from the supplied lock."""
    names = sorted(lock["datasets"]) if only is None else ([only] if isinstance(only, str) else sorted(set(only)))
    rows = []
    for name in names:
        dataset = lock["datasets"][name]
        files = dataset["files"]
        category = dataset["category"]
        rows.append({
            "name": name,
            "runs": len({file["run"] for file in files}) if category == "reads" else "",
            "files": len(files),
            "known_bytes": sum(file.get("size_bytes", 0) for file in files),
            "unknown_size_files": sum("size_bytes" not in file for file in files),
            "unpinned_files": sum("checksum" not in file for file in files),
            "destination": destination(lock["directory"], name, category, dataset["spec"]),
        })
    return rows
