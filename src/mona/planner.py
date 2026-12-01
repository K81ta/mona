"""Reconcile dataset declarations with locked members and their placements."""

from collections.abc import Mapping
import shlex

from .models import (
    CATEGORIES,
    LOCAL_MEASUREMENT,
    PLACEMENT_FIELDS,
    PROVIDER_PUBLISHED,
    USER_DECLARED,
    VERSION,
    SpecError,
    destination,
    file_destination,
    normalize_manifest,
    validate_lock,
    validate_placements,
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


def _declaration_changes(current, previous):
    changes = {}
    for name in sorted(current.keys() & previous.keys()):
        old = previous[name]
        fields = declaration_differences(old["category"], old["spec"], *current[name])
        if fields:
            changes[name] = fields
    return changes


def _uses_default_directory(category, spec):
    return category != "local" and not any(field in spec for field in PLACEMENT_FIELDS)


def _locked_defaults(previous):
    return {name for name, dataset in previous.items()
            if _uses_default_directory(dataset["category"], dataset["spec"])}


def refresh_command(names):
    options = (f"--refresh={shlex.quote(name)}" if name.startswith("-") else f"--refresh {shlex.quote(name)}"
               for name in sorted(names))
    return "mona lock " + " ".join(options)


def _reconciliation_hints(current, previous, changed, old_dir, new_dir):
    defaults = _locked_defaults(previous) if old_dir != new_dir else set()
    refresh = set(changed) | (defaults & current.keys())
    changes_directory = any(_uses_default_directory(*current[name]) for name in refresh) and old_dir != new_dir
    if changes_directory and defaults - current.keys():
        steps = f"run {refresh_command(changed)} and then mona lock" if changed else "run mona lock"
        new_defaults = {name for name, spec in current.items() if _uses_default_directory(*spec)}
        return [f"Temporarily restore directory to {old_dir!r} and {steps} to remove undeclared inputs.",
                f"Set directory to {new_dir!r} again and run {refresh_command(new_defaults)}."]
    hints = [f"Run {refresh_command(refresh)}."] if refresh else []
    if not refresh or current.keys() != previous.keys() or (old_dir != new_dir and not changes_directory):
        hints.append("Then run mona lock." if hints else "Run mona lock.")
    return hints


def lock_reconciliation(manifest, lock, *, project=None):
    """Return declaration differences and the commands that can reconcile them."""
    manifest = normalize_manifest(manifest, project=project)
    current = declarations(manifest)
    if lock is None:
        return ["missing mona.lock", *(f"{name}: missing from mona.lock" for name in current)], ["Run mona lock."]
    lock = validate_lock(lock, project=project)
    previous = lock["datasets"]
    changed = _declaration_changes(current, previous)
    differences = []
    if lock["directory"] != manifest["directory"]:
        differences.append(_value_change("directory", lock, manifest))
    for name in sorted(current.keys() | previous.keys()):
        if name not in previous:
            differences.append(f"{name}: missing from mona.lock")
        elif name not in current:
            differences.append(f"{name}: no longer declared in mona.toml")
        else:
            differences.extend(f"{name}: {change}" for change in changed.get(name, ()))
    hints = _reconciliation_hints(current, previous, changed, lock["directory"], manifest["directory"])
    return differences, hints if differences else []


def lock_differences(manifest, lock, *, project=None):
    return lock_reconciliation(manifest, lock, project=project)[0]


def locked_matches(manifest, lock, *, project=None):
    return not lock_differences(manifest, lock, project=project)


def _selection(spec):
    return {key: value for key, value in spec.items() if key not in PLACEMENT_FIELDS}


def _dataset(directory, name, category, spec, selected):
    """Build a lock entry from fresh resolution metadata."""
    if not isinstance(selected, Mapping) or not isinstance(selected.get("files"), list):
        raise SpecError(f"{name}: resolution did not return a file list")
    records = selected["files"]
    if "out" in spec and len(records) != 1:
        raise SpecError(f"{name}: out requires one file, but the selection has {len(records)}")
    dataset = {"category": category, "spec": spec, "files": []}
    if category == "reference":
        dataset["resolved"] = selected.get("resolved")
    source = PROVIDER_PUBLISHED
    if category == "local":
        source = LOCAL_MEASUREMENT
    elif category == "url" and "checksum" in spec:
        source = USER_DECLARED
    for record in records:
        if not isinstance(record, Mapping):
            raise SpecError(f"{name}: resolution returned an invalid file record")
        path = file_destination(directory, name, category, spec, record)
        file = dict(record, path=path)
        if "checksum" in file:
            file["checksum_source"] = source
        dataset["files"].append(file)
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
                if "checksum_source" in previous:
                    file["checksum_source"] = previous["checksum_source"]
            else:
                messages.append(f"{name}: {member}: content digest needs pinning")
    return messages


def _refresh_scope(refresh, current, previous):
    invalid = []
    for name in sorted(refresh - (current.keys() & previous.keys())):
        if name in current:
            invalid.append(f"{name}: missing from mona.lock. Run mona lock to register it first.")
        elif name in previous:
            invalid.append(f"{name}: no longer declared in mona.toml. Run mona lock to remove it.")
        else:
            invalid.append(f"{name}: unknown dataset")
    if invalid:
        raise SpecError("cannot refresh dataset(s):\n  " + "\n  ".join(invalid))
    return {name: current[name] for name in sorted(refresh)}


def _refresh_directory(old_dir, manifest, current, previous, refresh):
    directory = manifest["directory"]
    if old_dir == directory or not any(_uses_default_directory(*current[name]) for name in refresh):
        return old_dir
    unselected = _locked_defaults(previous) - refresh
    if not unselected:
        return directory
    names = ", ".join(sorted(unselected))
    change = f"directory: {old_dir!r} -> {directory!r}"
    if unselected - current.keys():
        hints = _reconciliation_hints(current, previous, _declaration_changes(current, previous), old_dir, directory)
    else:
        hints = [f"Run {refresh_command(refresh | unselected)} to refresh all affected inputs together."]
    raise SpecError(f"cannot adopt {change} without refreshing default-placed locked inputs: {names}\n"
                    + "\n".join(hints))


def _reject_plain_changes(manifest, old, current, previous):
    changes = _declaration_changes(current, previous)
    old_dir, new_dir = old["directory"], manifest["directory"]
    defaults = (_locked_defaults(previous) & current.keys()) if old_dir != new_dir else set()
    if not changes and not defaults:
        return
    differences = []
    for name in sorted(changes.keys() | defaults):
        differences.extend(f"{name}: {change}" for change in changes.get(name, ()))
        if name in defaults:
            differences.append(f"{name}: {_value_change('directory', old, manifest)}")
    hints = _reconciliation_hints(current, previous, changes, old_dir, new_dir)
    raise SpecError("locked declarations changed in mona.toml:\n  " + "\n  ".join(differences) + "\n"
                    + "\n".join(hints))


def plan(manifest, old_lock, resolve, refresh=(), *, project=None, report=None):
    """Return a consistent lock without transferring remote files or writing to disk.

    Resolve only new declarations for a plain lock, or previously locked
    declarations explicitly selected by name. The callback receives
    (category, name, spec) without placement fields and returns a mapping with
    files and, for reference datasets, resolved metadata.
    """
    # Validate placements after choosing which declarations will enter the lock.
    manifest = normalize_manifest(manifest, check_placements=False)
    directory = manifest["directory"]
    current = declarations(manifest)
    refresh = {refresh} if isinstance(refresh, str) else set(refresh)
    old = None if old_lock is None else validate_lock(old_lock)
    previous = {} if old is None else old["datasets"]
    if refresh:
        pending = _refresh_scope(refresh, current, previous)
        directory = _refresh_directory(old["directory"], manifest, current, previous, refresh)
        entries = {name: dataset for name, dataset in previous.items() if name not in refresh}
    else:
        if old is not None:
            _reject_plain_changes(manifest, old, current, previous)
        entries = {name: dataset for name, dataset in previous.items() if name in current}
        pending = {name: spec for name, spec in current.items() if name not in previous}
    placements = {name: (dataset["category"], dataset["spec"]) for name, dataset in entries.items()} | pending
    validate_placements(directory, placements, project)
    for name, (category, spec) in pending.items():
        selected = resolve(category, name, _selection(spec))
        entries[name] = _dataset(directory, name, category, spec, selected)
    result = validate_lock({"lock_version": VERSION, "directory": directory, "datasets": entries}, project=project)
    messages = []
    for name in sorted(refresh):
        updated = result["datasets"][name]
        if updated["category"] == previous[name]["category"] and updated["category"] in ("reference", "reads"):
            messages.extend(_refresh_archive(name, previous[name], updated))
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
