"""TOML declarations, semantic fingerprints, and relationship resolution."""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType

import tomlkit
from tomlkit.exceptions import TOMLKitError
from tomlkit.items import AoT

from .binding import Binding, Child, validate_forest
from .canonical import (
    ValidationError,
    atomic_write,
    digest,
    fields,
    placement_path,
    relative_path,
    text,
)
from .models import LogicalInput, Selection, source_url, validate_selections
from .reference_aliases import REFERENCE_PROVIDERS, assembly_name, gencode_version
from .versions import INTENT_SCHEMA

_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_PROVIDER = re.compile(r"[a-z][a-z0-9_-]*")
_PENDING_ID = re.compile(r"pending:sha256:[0-9a-f]{64}")
_PENDING_RECORD_ID = re.compile(r"pending-record:sha256:[0-9a-f]{64}")
_SNAPSHOT_ID = re.compile(r"snapshot:sha256:[0-9a-f]{64}")
_SCALAR_FIELDS = (
    "accession", "distribution", "release", "assembly", "url", "path", "placement", "output",
    "snapshot_id", "git_ref", "git_path",
)
_SET_FIELDS = ("members", "runs", "samples", "include", "exclude", "snapshot_selections")
_REQUEST_FIELDS = set(_SCALAR_FIELDS) | set(_SET_FIELDS) | {"expected_checksums"}
_SNAPSHOT_FIELDS = {"snapshot_id", "snapshot_selections", "git_ref", "git_path"}
_SOURCE_FIELDS = {
    "provider", "accession", "distribution", "release", "assembly", "url", "path", "snapshot_id", "git_ref", "git_path",
}
_SELECTOR_FIELDS = set(_SET_FIELDS)
_ARCHIVE_FIELDS = {"accession", "distribution", "release", "assembly"}
_SIMPLE_PROVIDERS = {"local", "url", "snapshot"}


def _match(value: object, pattern: re.Pattern, description: str) -> str:
    value = text(value)
    if not pattern.fullmatch(value):
        raise ValidationError(f"Invalid {description}")
    return value


def _strings(values: object) -> tuple[str, ...]:
    if not isinstance(values, (list, tuple)):
        raise ValidationError("Expected an array of strings")
    result = tuple(text(value) for value in values)
    if len(set(result)) != len(result):
        raise ValidationError("Duplicate array entry")
    return result


def _checksums(values: object) -> Mapping[str, str]:
    if not isinstance(values, Mapping):
        raise ValidationError("expected_checksums must be a table")
    result = {}
    for algorithm, checksum in values.items():
        length = {"sha256": 64, "md5": 32}.get(algorithm)
        if length is None or not re.fullmatch(rf"[0-9a-fA-F]{{{length}}}", text(checksum)):
            raise ValidationError("Expected a hexadecimal SHA-256 or MD5 digest")
        result[algorithm] = checksum.lower()
    return MappingProxyType(result)


@dataclass(frozen=True)
class Request:
    """One declared source or selector, identified by a stable project key."""

    key: str
    provider: str
    accession: str | None = None
    distribution: str | None = None
    release: str | None = None
    assembly: str | None = None
    url: str | None = None
    path: str | None = None
    placement: str | None = None
    output: str | None = None
    members: tuple[str, ...] = ()
    runs: tuple[str, ...] = ()
    samples: tuple[str, ...] = ()
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    expected_checksums: Mapping[str, str] = field(default_factory=dict)
    snapshot_id: str | None = None
    snapshot_selections: tuple[str, ...] = ()
    git_ref: str | None = None
    git_path: str | None = None

    def __post_init__(self):
        _match(self.key, _TOKEN, "request key")
        _match(self.provider, _PROVIDER, "provider name")
        for name in _SCALAR_FIELDS:
            value = getattr(self, name)
            if value is not None:
                text(value)
        if self.provider in REFERENCE_PROVIDERS:
            if self.assembly is not None:
                object.__setattr__(self, "assembly", text(assembly_name(self.assembly, self.provider)))
            if self.provider == "gencode":
                for name in ("accession", "release"):
                    value = getattr(self, name)
                    if value is not None and (version := gencode_version(value)) is not None:
                        object.__setattr__(self, name, version)
            elif self.accession is not None:
                object.__setattr__(self, "accession", text(assembly_name(self.accession, self.provider)))
        for name in _SET_FIELDS:
            object.__setattr__(self, name, _strings(getattr(self, name)))
        object.__setattr__(self, "expected_checksums", _checksums(self.expected_checksums))

        if self.url is not None:
            source_url(self.url)
        if self.path is not None:
            relative_path(self.path)
        if self.git_path is not None:
            relative_path(self.git_path)
        if self.git_ref is not None:
            # Compare Git refs as identifiers and pass them to an adapter as data.
            # Disallow option-like and revision-expression syntax at this boundary.
            if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]*", self.git_ref):
                raise ValidationError("Invalid Git reference")
            if "//" in self.git_ref or ".." in self.git_ref or self.git_ref.endswith(("/", ".")):
                raise ValidationError("Invalid Git reference")
        if self.snapshot_id is not None:
            _match(self.snapshot_id, _SNAPSHOT_ID, "expected Snapshot ID")
        if self.placement is not None:
            placement_path(self.placement)
        if self.output is not None:
            placement_path(self.output)
        if self.placement is not None and self.output is not None:
            raise ValidationError("placement and output are mutually exclusive")

        active = set(self.to_dict())
        if self.provider in _SIMPLE_PROVIDERS and active & _ARCHIVE_FIELDS:
            raise ValidationError("Archive selector fields require an archive provider")
        if self.provider != "snapshot" and active & _SNAPSHOT_FIELDS:
            raise ValidationError("Snapshot selector fields require the snapshot provider")
        if self.provider == "local":
            if self.path is None or self.url is not None:
                raise ValidationError("Local requests require a project-relative path")
        elif self.provider == "url":
            if self.url is None or self.path is not None:
                raise ValidationError("URL requests require a portable URL")
        elif self.provider == "snapshot":
            if (self.path is None) == (self.url is None):
                raise ValidationError("Snapshot requests require exactly one of path or URL")
            if (self.git_ref is not None or self.git_path is not None) and self.url is None:
                raise ValidationError("Remote Git selectors require a URL")
        elif (self.path is not None or self.url is not None
              or (self.accession is None and self.release is None and self.assembly is None)):
            raise ValidationError("Archive requests require an accession, release, or assembly")
        if self.provider in {"local", "url"} and active & _SELECTOR_FIELDS:
            raise ValidationError("Single-file requests do not accept member selectors")
        for member in self.members:
            relative_path(member)

    @classmethod
    def from_dict(cls, value: object) -> "Request":
        data = fields(value, {"key", "provider"}, _REQUEST_FIELDS)
        for name in data.keys() & set(_SCALAR_FIELDS):
            text(data[name])
        return cls(**data)

    def to_dict(self) -> dict:
        result = {"key": self.key, "provider": self.provider}
        for name in _SCALAR_FIELDS:
            value = getattr(self, name)
            if value is not None:
                result[name] = value
        for name in _SET_FIELDS:
            value = getattr(self, name)
            if value:
                result[name] = sorted(value)
        if self.expected_checksums:
            result["expected_checksums"] = dict(self.expected_checksums)
        return result

    @property
    def fingerprint(self) -> str:
        return digest("request", self.to_dict())


def _request_ref(value: str) -> tuple[str, str | None] | None:
    text(value)
    if not value.startswith("request:"):
        return None
    key, separator, member = value[len("request:"):].partition("#")
    _match(key, _TOKEN, "request key in relationship reference")
    return key, relative_path(member) if separator else None


def _placeholder(ref: str) -> str:
    return digest("intent-ref", ref) if _request_ref(ref) else ref


@dataclass(frozen=True)
class IntentSelection:
    """A named set that may select resolved inputs or named requests."""

    name: str
    members: tuple[str, ...]

    def __post_init__(self):
        object.__setattr__(self, "members", _strings(self.members))
        Selection(self.name, tuple(map(_placeholder, self.members)))

    @classmethod
    def from_dict(cls, value: object) -> "IntentSelection":
        return cls(**fields(value, {"name", "members"}))

    def to_dict(self) -> dict:
        return {"name": self.name, "members": sorted(self.members)}


@dataclass(frozen=True)
class IntentChild:
    role: str
    ref: str

    def __post_init__(self):
        Child(self.role, _placeholder(self.ref))

    @classmethod
    def from_dict(cls, value: object) -> "IntentChild":
        return cls(**fields(value, {"role", "ref"}))

    def to_dict(self) -> dict:
        return {"role": self.role, "ref": self.ref}


@dataclass(frozen=True)
class IntentBinding:
    """A binding declaration whose input references may need resolution."""

    id: str
    kind: str
    children: tuple[IntentChild, ...]
    sample_key: str | None = None
    label: str | None = None

    def __post_init__(self):
        children = tuple(self.children)
        if any(not isinstance(child, IntentChild) for child in children):
            raise ValidationError("Draft bindings require IntentChild entries")
        object.__setattr__(self, "children", children)
        self._as_binding(_placeholder)

    @classmethod
    def from_dict(cls, value: object) -> "IntentBinding":
        data = fields(value, {"id", "kind", "children"}, {"sample_key", "label"})
        if not isinstance(data["children"], list):
            raise ValidationError("children must be an array")
        for name in data.keys() & {"sample_key", "label"}:
            text(data[name])
        children = tuple(IntentChild.from_dict(child) for child in data["children"])
        return cls(**{**data, "children": children})

    def _as_binding(self, replace_ref) -> Binding:
        children = tuple(Child(child.role, replace_ref(child.ref)) for child in self.children)
        return Binding(self.id, self.kind, children, sample_key=self.sample_key, label=self.label)

    def to_dict(self) -> dict:
        binding = self._as_binding(_placeholder)
        result = binding.to_dict()
        children = self.children
        if not binding.ordered:
            children = sorted(children, key=lambda child: (child.role, child.ref))
        result["children"] = [child.to_dict() for child in children]
        return result


@dataclass(frozen=True)
class RequestChange:
    key: str
    fields: tuple[str, ...]
    source_changed: bool
    selector_changed: bool
    placement_changed: bool
    constraints_changed: bool


@dataclass(frozen=True)
class IntentChanges:
    added: tuple[str, ...]
    removed: tuple[str, ...]
    modified: tuple[RequestChange, ...]
    selections_changed: bool
    bindings_changed: bool


@dataclass(frozen=True)
class Intent:
    requests: tuple[Request, ...] = ()
    selections: tuple[IntentSelection, ...] = ()
    bindings: tuple[IntentBinding, ...] = ()
    pending_id: str | None = None
    pending_record_id: str | None = None
    _document: str | None = field(init=False, default=None, compare=False, repr=False)

    def __post_init__(self):
        for field_name, element_type, key in (
            ("requests", Request, "key"), ("selections", IntentSelection, "name"),
            ("bindings", IntentBinding, "id"),
        ):
            items = tuple(getattr(self, field_name))
            if any(not isinstance(item, element_type) for item in items):
                raise ValidationError(f"Invalid item in {field_name}")
            if len({getattr(item, key) for item in items}) != len(items):
                raise ValidationError(f"Duplicate identifier in {field_name}")
            object.__setattr__(self, field_name, items)
        if (self.pending_id is None) != (self.pending_record_id is None):
            raise ValidationError("Pending scope and record identifiers must be present together")
        if self.pending_id is not None:
            _match(self.pending_id, _PENDING_ID, "pending identifier")
            _match(self.pending_record_id, _PENDING_RECORD_ID, "pending record identifier")
        self._validate_request_refs()

    def _validate_request_refs(self):
        request_keys = {request.key for request in self.requests}
        refs = [ref for selection in self.selections for ref in selection.members]
        refs.extend(child.ref for binding in self.bindings for child in binding.children)
        for ref in refs:
            parsed = _request_ref(ref)
            if parsed is not None and parsed[0] not in request_keys:
                raise ValidationError(f"Unknown request in relationship reference: {parsed[0]}")

    @property
    def fingerprint(self) -> str:
        return digest("intent", self.to_dict(include_pending=False))

    def to_dict(self, *, include_pending: bool = True) -> dict:
        result = {
            "schema": INTENT_SCHEMA,
            "requests": [item.to_dict() for item in sorted(self.requests, key=lambda item: item.key)],
            "selections": [item.to_dict() for item in sorted(self.selections, key=lambda item: item.name)],
            "bindings": [item.to_dict() for item in sorted(self.bindings, key=lambda item: item.id)],
        }
        if include_pending and self.pending_id is not None:
            result["pending_id"] = self.pending_id
            result["pending_record_id"] = self.pending_record_id
        return result

    @classmethod
    def from_dict(cls, value: object) -> "Intent":
        data = fields(
            value, {"schema"}, {"requests", "selections", "bindings", "pending_id", "pending_record_id"},
        )
        if data["schema"] != INTENT_SCHEMA:
            raise ValidationError("Unsupported Intent schema")

        def parse_many(key, parser):
            values = data.get(key, [])
            if not isinstance(values, list):
                raise ValidationError(f"{key} must be an array")
            return tuple(parser(item) for item in values)

        pending_id = text(data["pending_id"]) if "pending_id" in data else None
        pending_record_id = text(data["pending_record_id"]) if "pending_record_id" in data else None
        return cls(
            parse_many("requests", Request.from_dict), parse_many("selections", IntentSelection.from_dict),
            parse_many("bindings", IntentBinding.from_dict), pending_id, pending_record_id,
        )

    def changes_from(self, previous: "Intent") -> IntentChanges:
        current = {request.key: request.to_dict() for request in self.requests}
        old = {request.key: request.to_dict() for request in previous.requests}
        modified = []
        for key in sorted(current.keys() & old.keys()):
            before, after = old[key], current[key]
            changed = {name for name in before.keys() | after.keys() if before.get(name) != after.get(name)}
            if changed:
                modified.append(RequestChange(
                    key, tuple(sorted(changed)), bool(changed & _SOURCE_FIELDS), bool(changed & _SELECTOR_FIELDS),
                    bool(changed & {"placement", "output"}), "expected_checksums" in changed,
                ))
        current_semantics, previous_semantics = self.to_dict(), previous.to_dict()
        return IntentChanges(
            tuple(sorted(current.keys() - old.keys())), tuple(sorted(old.keys() - current.keys())),
            tuple(modified), current_semantics["selections"] != previous_semantics["selections"],
            current_semantics["bindings"] != previous_semantics["bindings"],
        )

    def resolve_relationships(
        self, members: Mapping[str, Iterable[LogicalInput]],
    ) -> tuple[tuple[Selection, ...], tuple[Binding, ...]]:
        """Expand adopted request membership into exact input occurrences."""
        if set(members) != {request.key for request in self.requests}:
            raise ValidationError("Resolved membership does not match the Intent request keys")
        resolved = {key: tuple(entries) for key, entries in members.items()}
        inputs = {}
        by_member = {}
        for key, entries in resolved.items():
            for entry in entries:
                if entry.id in inputs and inputs[entry.id] != entry:
                    raise ValidationError(f"Inconsistent resolution for input {entry.id}")
                inputs[entry.id] = entry
                for source in entry.sources:
                    if source.member is not None:
                        by_member.setdefault((key, source.member), set()).add(entry.id)

        def expand(ref):
            parsed = _request_ref(ref)
            if parsed is None:
                return (ref,)
            key, member = parsed
            if member is not None:
                matches = by_member.get((key, member), ())
            else:
                matches = {entry.id for entry in resolved[key]}
            if not matches:
                raise ValidationError(f"No resolved input for relationship reference {ref}")
            return tuple(sorted(matches))

        def one(ref):
            ids = expand(ref)
            if len(ids) != 1:
                raise ValidationError(f"Binding reference resolves to more than one input: {ref}")
            return ids[0]

        selections = tuple(
            Selection(item.name, tuple(sorted({selected for ref in item.members for selected in expand(ref)})))
            for item in sorted(self.selections, key=lambda item: item.name)
        )
        bindings = tuple(item._as_binding(one) for item in sorted(self.bindings, key=lambda item: item.id))
        validate_selections(selections, tuple(inputs.values()))
        validate_forest(bindings, tuple(inputs.values()))
        return selections, bindings

    def with_pending(self, pending_id: str | None, pending_record_id: str | None) -> "Intent":
        """Set or clear the adopted scope and exact progress references together."""
        if (pending_id, pending_record_id) == (self.pending_id, self.pending_record_id):
            return self
        updated = replace(self, pending_id=pending_id, pending_record_id=pending_record_id)
        document = tomlkit.parse(dumps_intent(self))
        for key, value in (("pending_id", pending_id), ("pending_record_id", pending_record_id)):
            if value is None:
                if key in document:
                    del document[key]
            else:
                document[key] = value
        return _with_document(updated, document.as_string())

    def with_request(self, value: Request) -> "Intent":
        return self._with_entry("requests", "key", value)

    def with_selection(self, value: IntentSelection) -> "Intent":
        return self._with_entry("selections", "name", value)

    def with_binding(self, value: IntentBinding) -> "Intent":
        return self._with_entry("bindings", "id", value)

    def without_requests(self, keys: Iterable[str]) -> "Intent":
        return self._without_entries("requests", "key", keys)

    def without_selections(self, names: Iterable[str]) -> "Intent":
        return self._without_entries("selections", "name", names)

    def without_bindings(self, ids: Iterable[str]) -> "Intent":
        return self._without_entries("bindings", "id", ids)

    def _with_entry(self, collection: str, key: str, value) -> "Intent":
        items = getattr(self, collection)
        identifier = getattr(value, key)
        position = next((i for i, item in enumerate(items) if getattr(item, key) == identifier), len(items))
        new_fields = value.to_dict()
        if position < len(items) and items[position].to_dict() == new_fields:
            return self
        updated = replace(self, **{collection: items[:position] + (value,) + items[position + 1:]})
        document = tomlkit.parse(dumps_intent(self))
        if collection not in document:
            document[collection] = tomlkit.aot()
        entries = document[collection]
        if position == len(items):
            entries.append(_table(new_fields, inline=not isinstance(entries, AoT)))
        else:
            _update_table(entries[position], items[position].to_dict(), new_fields)
        return _with_document(updated, document.as_string())

    def _without_entries(self, collection: str, key: str, identifiers: Iterable[str]) -> "Intent":
        keys = set(identifiers)
        if not keys:
            return self
        items = getattr(self, collection)
        indices = [i for i, item in enumerate(items) if getattr(item, key) in keys]
        if len(indices) != len(keys):
            raise ValidationError(f"Unknown identifier in {collection}")
        kept = tuple(item for item in items if getattr(item, key) not in keys)
        updated = replace(self, **{collection: kept})
        document = tomlkit.parse(dumps_intent(self))
        for i in reversed(indices):
            del document[collection][i]
        if not kept:
            del document[collection]
        return _with_document(updated, document.as_string())


def _with_document(intent: Intent, document: str) -> Intent:
    object.__setattr__(intent, "_document", document)
    return intent


def _table(value: dict, *, inline: bool = False):
    result = tomlkit.inline_table() if inline else tomlkit.table()
    for key, item in value.items():
        result[key] = item
    return result


def _update_table(table, previous: dict, current: dict) -> None:
    for key in previous.keys() - current.keys():
        del table[key]
    for key, value in current.items():
        old_value = previous.get(key)
        if old_value == value:
            continue
        if isinstance(old_value, dict) and isinstance(value, dict):
            _update_table(table[key], old_value, value)
        else:
            table[key] = value


def loads_intent(data: str | bytes) -> Intent:
    """Read versioned TOML without converting or rewriting old formats."""
    try:
        original = data.decode("utf-8") if isinstance(data, bytes) else data
        original.encode("utf-8")
        document = tomlkit.parse(original)
    except (TOMLKitError, UnicodeError) as exc:
        raise ValidationError("Invalid UTF-8 TOML Intent") from exc
    unwrapped = document.unwrap()
    if "schema" not in unwrapped and unwrapped.get("version") == 6:
        raise ValidationError("Format 6 declarations require the legacy reader")
    return _with_document(Intent.from_dict(unwrapped), original)


def dumps_intent(intent: Intent) -> str:
    """Serialize Intent, retaining the original comments and unaffected format."""
    if intent._document is not None:
        return intent._document
    document = tomlkit.document()
    document["schema"] = INTENT_SCHEMA
    if intent.pending_id is not None:
        document["pending_id"] = intent.pending_id
        document["pending_record_id"] = intent.pending_record_id
    for key in ("requests", "selections", "bindings"):
        values = getattr(intent, key)
        if values:
            entries: AoT = tomlkit.aot()
            for value in values:
                entries.append(_table(value.to_dict()))
            document[key] = entries
    return document.as_string()


def read_intent(path: Path) -> Intent:
    return loads_intent(Path(path).read_bytes())


def write_intent(path: Path, intent: Intent, *, overwrite: bool = False) -> None:
    atomic_write(path, dumps_intent(intent).encode("utf-8"), overwrite=overwrite)
