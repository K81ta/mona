"""Reconcile dataset declarations with locked members and their placements."""

import shlex
from collections.abc import Mapping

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
    normalize_dataset,
    normalize_manifest,
    validate_lock,
    validate_lock_layout,
    validate_placements,
    with_checksum,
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


def _uses_default_directory(category, spec):
    return category != "local" and not any(field in spec for field in PLACEMENT_FIELDS)


def _locked_defaults(previous):
    return {name for name, dataset in previous.items()
            if _uses_default_directory(dataset["category"], dataset["spec"])}


def refresh_command(names):
    options = (f"--refresh={shlex.quote(name)}" if name.startswith("-") else f"--refresh {shlex.quote(name)}"
               for name in sorted(names))
    return "mona lock " + " ".join(options)


class DeclarationChanges:
    """Compare a normalized manifest with its locked declaration snapshot."""

    def __init__(self, manifest, lock):
        self.current = declarations(manifest)
        self.previous = {} if lock is None else lock["datasets"]
        self.directory = manifest["directory"]
        self.old_directory = None if lock is None else lock["directory"]
        self.added = self.current.keys() - self.previous.keys()
        self.removed = self.previous.keys() - self.current.keys()
        self.changed = {}
        for name in self.current.keys() & self.previous.keys():
            old = self.previous[name]
            fields = declaration_differences(old["category"], old["spec"], *self.current[name])
            if fields:
                self.changed[name] = fields
        self.defaults = _locked_defaults(self.previous) if self.old_directory != self.directory else set()

    def hints(self):
        refresh = self.changed.keys() | (self.defaults & self.current.keys())
        changes_directory = self.old_directory != self.directory and any(
            _uses_default_directory(*self.current[name]) for name in refresh
        )
        if changes_directory and self.defaults & self.removed:
            steps = f"run {refresh_command(self.changed)} and then mona lock" if self.changed else "run mona lock"
            new_defaults = {name for name, spec in self.current.items() if _uses_default_directory(*spec)}
            return [f"Temporarily restore directory to {self.old_directory!r} and {steps} to remove undeclared inputs.",
                    f"Set directory to {self.directory!r} again and run {refresh_command(new_defaults)}."]
        hints = [f"Run {refresh_command(refresh)}."] if refresh else []
        if not refresh or self.added or self.removed or (self.old_directory != self.directory and not changes_directory):
            hints.append("Then run mona lock." if hints else "Run mona lock.")
        return hints

    def reconciliation(self):
        if self.old_directory is None:
            return ["missing mona.lock", *(f"{name}: missing from mona.lock" for name in self.current)], ["Run mona lock."]
        differences = []
        if self.old_directory != self.directory:
            differences.append(f"directory: {self.old_directory!r} -> {self.directory!r}")
        for name in sorted(self.added | self.removed | self.changed.keys()):
            if name in self.added:
                differences.append(f"{name}: missing from mona.lock")
            elif name in self.removed:
                differences.append(f"{name}: no longer declared in mona.toml")
            else:
                differences.extend(f"{name}: {change}" for change in self.changed[name])
        return differences, self.hints() if differences else []

    def plain_scope(self):
        defaults = self.defaults & self.current.keys()
        if self.changed or defaults:
            differences = []
            for name in sorted(self.changed.keys() | defaults):
                differences.extend(f"{name}: {change}" for change in self.changed.get(name, ()))
                if name in defaults:
                    differences.append(f"{name}: directory: {self.old_directory!r} -> {self.directory!r}")
            raise SpecError("locked declarations changed in mona.toml:\n  " + "\n  ".join(differences) + "\n"
                            + "\n".join(self.hints()))
        entries = {name: dataset for name, dataset in self.previous.items() if name not in self.removed}
        pending = {name: self.current[name] for name in sorted(self.added)}
        return self.directory, entries, pending

    def refresh_scope(self, refresh):
        invalid = []
        for name in sorted(refresh - (self.current.keys() & self.previous.keys())):
            if name in self.added:
                invalid.append(f"{name}: missing from mona.lock. Run mona lock to register it first.")
            elif name in self.removed:
                invalid.append(f"{name}: no longer declared in mona.toml. Run mona lock to remove it.")
            else:
                invalid.append(f"{name}: unknown dataset")
        if invalid:
            raise SpecError("cannot refresh dataset(s):\n  " + "\n  ".join(invalid))
        pending = {name: self.current[name] for name in sorted(refresh)}
        directory = self.old_directory
        if directory != self.directory and any(_uses_default_directory(*spec) for spec in pending.values()):
            unselected = self.defaults - refresh
            if unselected:
                names = ", ".join(sorted(unselected))
                hints = (self.hints() if unselected & self.removed else
                         [f"Run {refresh_command(refresh | unselected)} to refresh all affected inputs together."])
                raise SpecError(f"cannot adopt directory: {directory!r} -> {self.directory!r} without refreshing "
                                f"default-placed locked inputs: {names}\n" + "\n".join(hints))
            directory = self.directory
        entries = {name: dataset for name, dataset in self.previous.items() if name not in refresh}
        return directory, entries, pending


def lock_reconciliation(manifest, lock, *, project=None):
    manifest = normalize_manifest(manifest, project=project)
    previous = None if lock is None else validate_lock(lock, project=project)
    return DeclarationChanges(manifest, previous).reconciliation()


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
        for file in dataset["files"]:
            yield (*distribution, file["member"]), file
    else:
        for file in dataset["files"]:
            yield (file["archive"], file["run"], dataset["spec"]["format"], file["member"]), file


def _member_description(category, file, dataset):
    if category == "reads":
        details = [file["archive"], file["run"], dataset["spec"]["format"]]
    else:
        resolved = dataset["resolved"]
        details = [resolved[key] for key in ("provider", "assembly", "release", "annotation") if key in resolved]
    return f"{file['member']} ({', '.join(details)})"


def _refresh_archive(name, before, after):
    category = after["category"]
    old = dict(_archive_members(before))
    new = list(_archive_members(after))
    identities = {identity for identity, _ in new}
    messages = []
    for identity, file in old.items():
        if identity not in identities:
            messages.append(f"{name}: removed archive member {_member_description(category, file, before)}")
    for index, (identity, file) in enumerate(new):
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
                after["files"][index] = with_checksum(file, previous["checksum"], previous.get("checksum_source"))
            else:
                messages.append(f"{name}: {member}: content digest needs pinning")
    return messages


def plan(manifest, old_lock, resolve, refresh=(), *, project=None, report=None):
    """Return a consistent lock without transferring remote files or writing to disk.

    Resolve only new declarations for a plain lock, or previously locked
    declarations explicitly selected by name. The callback receives
    (category, name, spec) without placement fields and returns a mapping with
    files and, for reference datasets, resolved metadata.
    """
    manifest = normalize_manifest(manifest, check_placements=False)
    old = None if old_lock is None else validate_lock(old_lock)
    return plan_changes(DeclarationChanges(manifest, old), resolve, refresh, project=project, report=report)


def plan_changes(changes, resolve, refresh=(), *, project=None, report=None):
    """Resolve the proposed snapshot, reusing normalized entries where possible."""
    refresh = {refresh} if isinstance(refresh, str) else set(refresh)
    directory, entries, pending = changes.refresh_scope(refresh) if refresh else changes.plain_scope()
    if pending:
        placements = {name: (dataset["category"], dataset["spec"]) for name, dataset in entries.items()} | pending
        validate_placements(directory, placements, project, resolved=entries)
    messages = []
    for name, (category, spec) in pending.items():
        selected = resolve(category, name, _selection(spec))
        dataset = normalize_dataset(directory, name, _dataset(directory, name, category, spec, selected))
        if name in refresh and category in ("reference", "reads") and changes.previous[name]["category"] == category:
            messages.extend(_refresh_archive(name, changes.previous[name], dataset))
        entries[name] = dataset
    entries = dict(sorted(entries.items()))
    validate_lock_layout(directory, entries, project)
    result = {"lock_version": VERSION, "directory": directory, "datasets": entries}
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
