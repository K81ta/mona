"""Portable, content-pinned datasets and their canonical identity."""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import cached_property
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, TypeVar

from .binding import Binding, validate_forest
from .canonical import (
    ValidationError,
    atomic_write,
    canonicalize,
    digest,
    fields,
    loads,
    relative_path,
    text,
)
from .identity import dataset_id
from .models import (
    Content,
    LogicalInput,
    Selection,
    portable_text,
    source_url,
    validate_selections,
)
from .versions import CANONICALIZATION, PENDING_SCHEMA, SNAPSHOT_SCHEMA

if TYPE_CHECKING:
    from .pending import PendingResolution

SNAPSHOT_DOMAIN = "snapshot"
DATASET_DOMAIN = "mona.dataset/1"
INTENT_DOMAIN = "intent"
REQUEST_DOMAIN = "request"
IMPORT_BASE_DOMAIN = "import-base"
IMPORT_FIELDS = frozenset({"content", "sources", "path", "role", "selections", "bindings"})

_DATA_FIELDS = {"intent_fingerprint", "inputs", "requests", "selections", "bindings", "metadata", "imports"}
_SNAPSHOT_FIELDS = _DATA_FIELDS | {"schema", "canonicalization", "snapshot_id", "dataset_id"}
_HEX_DIGEST = re.compile(r"[0-9a-f]{64}")
_COMMIT = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_DOI = re.compile(r"10\.[0-9]{4,}/[^\s]+")
_T = TypeVar("_T")


def validate_digest(value: object, domain: str) -> str:
    """Validate a domain-prefixed full SHA-256 identifier."""
    value = text(value)
    prefix = f"{domain}:sha256:"
    if not value.startswith(prefix) or not _HEX_DIGEST.fullmatch(value[len(prefix):]):
        raise ValidationError(f"invalid {domain} digest")
    return value


def _typed(items: Sequence[object], cls: type[_T], name: str) -> tuple[_T, ...]:
    if not isinstance(items, (tuple, list)) or not all(isinstance(item, cls) for item in items):
        raise ValidationError(f"{name} must be a sequence of {cls.__name__} values")
    return tuple(items)


def _array(value: object, parse: Callable[[object], _T]) -> tuple[_T, ...]:
    if type(value) is not list:
        raise ValidationError("expected a JSON array")
    return tuple(parse(item) for item in value)


def _utf16(value: str) -> bytes:
    return value.encode("utf-16-be")


def _ids(values: Sequence[str]) -> tuple[str, ...]:
    result = tuple(text(value) for value in _typed(values, str, "identifiers"))
    if len(result) != len(set(result)):
        raise ValidationError("duplicate identifier")
    return tuple(sorted(result, key=_utf16))


def _keyed(values: Sequence[_T], key: Callable[[_T], str], name: str) -> tuple[_T, ...]:
    keyed = {key(value): value for value in values}
    if len(keyed) != len(values):
        raise ValidationError(f"duplicate {name}")
    return tuple(keyed[value] for value in sorted(keyed, key=_utf16))


def _optional_fields(value: dict, parsers: dict[str, Callable]) -> dict:
    return {key: parse(value[key]) for key, parse in parsers.items() if key in value}


@dataclass(frozen=True)
class RequestLayout:
    """The adopted layout rule and provider-relative paths before applying it."""

    paths: Mapping[str, str]
    placement: str | None = None
    output: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.paths, Mapping):
            raise ValidationError("request layout paths must be keyed by logical input")
        object.__setattr__(self, "paths", MappingProxyType({
            text(key): relative_path(value) for key, value in self.paths.items()
        }))
        if self.placement is not None:
            relative_path(self.placement)
        if self.output is not None:
            relative_path(self.output)
            if self.placement is not None:
                raise ValidationError("request layout cannot contain both an output and a placement prefix")

    def __hash__(self) -> int:
        return hash((self.placement, self.output, frozenset(self.paths.items())))

    def to_dict(self) -> dict:
        return {"paths": dict(self.paths), "placement": self.placement, "output": self.output}

    @classmethod
    def from_dict(cls, value: object) -> RequestLayout:
        return cls(**fields(value, {"paths", "placement", "output"}))


@dataclass(frozen=True)
class RequestResolution:
    """The concrete membership adopted for one keyed Intent request."""

    key: str
    fingerprint: str
    members: tuple[str, ...]
    layout: RequestLayout | None = None

    def __post_init__(self) -> None:
        portable_text(self.key)
        validate_digest(self.fingerprint, REQUEST_DOMAIN)
        object.__setattr__(self, "members", _ids(self.members))
        if self.layout is not None and (
            not isinstance(self.layout, RequestLayout) or self.layout.paths.keys() - set(self.members)
        ):
            raise ValidationError("request layout references an input outside the adopted request")

    def with_members(self, members: tuple[str, ...]) -> RequestResolution:
        layout = self.layout
        if layout is not None:
            selected = set(members)
            layout = replace(layout, paths={key: path for key, path in layout.paths.items() if key in selected})
        return replace(self, members=members, layout=layout)

    def to_dict(self) -> dict:
        result = {"key": self.key, "fingerprint": self.fingerprint, "members": list(self.members)}
        if self.layout is not None:
            result["layout"] = self.layout.to_dict()
        return result

    @classmethod
    def from_dict(cls, value: object) -> RequestResolution:
        value = fields(value, {"key", "fingerprint", "members"}, {"layout"})
        return cls(value["key"], value["fingerprint"], _array(value["members"], text),
                   RequestLayout.from_dict(value["layout"]) if "layout" in value else None)


@dataclass(frozen=True)
class Citation:
    """A shareable citation."""

    title: str
    doi: str | None = None
    url: str | None = None

    def __post_init__(self) -> None:
        portable_text(self.title)
        if self.doi is not None and not _DOI.fullmatch(portable_text(self.doi)):
            raise ValidationError("invalid citation DOI")
        if self.url is not None:
            source_url(self.url)

    def to_dict(self) -> dict:
        return {
            key: value
            for key, value in (("title", self.title), ("doi", self.doi), ("url", self.url))
            if value is not None
        }

    @classmethod
    def from_dict(cls, value: object) -> Citation:
        value = fields(value, {"title"}, {"doi", "url"})
        return cls(value["title"], **_optional_fields(value, {"doi": portable_text, "url": source_url}))


@dataclass(frozen=True)
class SnapshotMetadata:
    """Allowlisted display fields included in Snapshot identity."""

    title: str | None = None
    description: str | None = None
    license_url: str | None = None
    citations: tuple[Citation, ...] = ()

    def __post_init__(self) -> None:
        for value in (self.title, self.description):
            if value is not None:
                portable_text(value)
        if self.license_url is not None:
            source_url(self.license_url)
        citations = _typed(self.citations, Citation, "citations")
        keyed = {canonicalize(citation.to_dict()): citation for citation in citations}
        if len(keyed) != len(citations):
            raise ValidationError("duplicate citation")
        object.__setattr__(self, "citations", tuple(keyed[key] for key in sorted(keyed)))

    def to_dict(self) -> dict:
        result = {
            key: value
            for key, value in (
                ("title", self.title), ("description", self.description), ("license_url", self.license_url)
            )
            if value is not None
        }
        if self.citations:
            result["citations"] = [citation.to_dict() for citation in self.citations]
        return result

    @classmethod
    def from_dict(cls, value: object) -> SnapshotMetadata:
        value = fields(value, set(), {"title", "description", "license_url", "citations"})
        return cls(**_optional_fields(value, {
            "title": portable_text,
            "description": portable_text,
            "license_url": source_url,
            "citations": lambda items: _array(items, Citation.from_dict),
        }))


@dataclass(frozen=True)
class ImportedInput:
    """An imported input occurrence and optional field-level comparison bases."""

    source_input_id: str
    target_input_id: str
    fingerprints: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        portable_text(self.source_input_id)
        portable_text(self.target_input_id)
        if not isinstance(self.fingerprints, Mapping):
            raise ValidationError("import base fingerprints must be an object")
        if set(self.fingerprints) - IMPORT_FIELDS:
            raise ValidationError("unknown import base field")
        for value in self.fingerprints.values():
            validate_digest(value, IMPORT_BASE_DOMAIN)
        object.__setattr__(self, "fingerprints", MappingProxyType(dict(self.fingerprints)))

    def to_dict(self) -> dict:
        return {
            "source_input_id": self.source_input_id,
            "target_input_id": self.target_input_id,
            "fingerprints": dict(self.fingerprints),
        }

    @classmethod
    def from_dict(cls, value: object) -> ImportedInput:
        value = fields(value, {"source_input_id", "target_input_id", "fingerprints"})
        return cls(value["source_input_id"], value["target_input_id"], value["fingerprints"])


def import_field_fingerprint(name: str, value: object) -> str:
    """Compute the comparison base for one normalized imported field."""
    if name not in IMPORT_FIELDS:
        raise ValidationError("unknown import base field")
    return digest(IMPORT_BASE_DOMAIN, [name, value])


@dataclass(frozen=True)
class ImportRecord:
    """The source definition and the scoped base for its copied inputs."""

    snapshot_id: str
    members: tuple[ImportedInput, ...]
    url: str | None = None
    commit: str | None = None

    def __post_init__(self) -> None:
        validate_digest(self.snapshot_id, SNAPSHOT_DOMAIN)
        if self.url is not None:
            source_url(self.url)
        if self.commit is not None and not _COMMIT.fullmatch(text(self.commit)):
            raise ValidationError("an import commit requires a full Git object ID")
        members = _typed(self.members, ImportedInput, "import members")
        if not members:
            raise ValidationError("an import must contain at least one input")
        # A repeated import can deliberately yield distinct target occurrences.
        object.__setattr__(self, "members", _keyed(members, lambda item: item.target_input_id, "import target"))

    def to_dict(self) -> dict:
        result = {"snapshot_id": self.snapshot_id, "members": [item.to_dict() for item in self.members]}
        for key, value in (("url", self.url), ("commit", self.commit)):
            if value is not None:
                result[key] = value
        return result

    @classmethod
    def from_dict(cls, value: object) -> ImportRecord:
        value = fields(value, {"snapshot_id", "members"}, {"url", "commit"})
        return cls(
            value["snapshot_id"],
            _array(value["members"], ImportedInput.from_dict),
            **_optional_fields(value, {"url": source_url, "commit": text}),
        )


def _paths_are_distinct(inputs: tuple[LogicalInput, ...]) -> None:
    """Reject overlapping destinations on case-insensitive, Unicode-normalizing volumes."""
    paths = {}
    file_marker = None
    for item in inputs:
        level = paths
        for part in item.path.split("/"):
            if file_marker in level:
                raise ValidationError("an input placement path is an ancestor of another input path")
            key = unicodedata.normalize("NFD", unicodedata.normalize("NFD", part).casefold())
            level = level.setdefault(key, {})
        if level:
            raise ValidationError("duplicate or overlapping input placement path")
        level[file_marker] = True


def _validate_source_expectations(item: LogicalInput, content: Content) -> None:
    for source in item.sources:
        expected = source.checksums.get("sha256")
        if source.bsd_checksum is not None and not source.bsd_checksum.matches_size(content.size):
            raise ValidationError("pinned Content size conflicts with the Source BSD block count")
        if expected is not None and expected != content.sha256:
            raise ValidationError("pinned content conflicts with source SHA-256 evidence")


def _normalize_data(data: Snapshot | PendingResolution, *, pinned: bool) -> None:
    """Validate and normalize fields shared by both portable formats."""
    validate_digest(data.intent_fingerprint, INTENT_DOMAIN)
    if not isinstance(data.metadata, SnapshotMetadata):
        raise ValidationError("invalid snapshot metadata")

    for attr, cls, key in (
        ("inputs", LogicalInput, lambda item: item.id),
        ("requests", RequestResolution, lambda item: item.key),
        ("selections", Selection, lambda item: item.name),
        ("bindings", Binding, lambda item: item.id),
    ):
        object.__setattr__(data, attr, _keyed(_typed(getattr(data, attr), cls, attr), key, attr))

    imports = _typed(data.imports, ImportRecord, "imports")
    keyed_imports = {canonicalize(item.to_dict()): item for item in imports}
    if len(keyed_imports) != len(imports):
        raise ValidationError("duplicate import record")
    object.__setattr__(data, "imports", tuple(keyed_imports[key] for key in sorted(keyed_imports)))

    input_ids = {item.id for item in data.inputs}
    members = {member for request in data.requests for member in request.members}
    if members != input_ids:
        raise ValidationError("request mappings must reference all inputs and only existing inputs")
    imported_ids = set()
    for record in data.imports:
        for member in record.members:
            if member.target_input_id not in input_ids:
                raise ValidationError("import record references an unknown input")
            if member.target_input_id in imported_ids:
                raise ValidationError("input has multiple import bases")
            imported_ids.add(member.target_input_id)

    _paths_are_distinct(data.inputs)
    validate_selections(data.selections, data.inputs)
    validate_forest(data.bindings, data.inputs)
    sizes = {}
    for item in data.inputs:
        if item.content is None:
            if pinned:
                raise ValidationError("snapshot contains an unpinned input")
            continue
        _validate_source_expectations(item, item.content)
        previous = sizes.setdefault(item.content.sha256, item.content.size)
        if item.content.size != previous:
            raise ValidationError("one Content ID has conflicting sizes")


def _data_dict(data: Snapshot | PendingResolution) -> dict:
    return {
        "intent_fingerprint": data.intent_fingerprint,
        "inputs": [item.to_dict() for item in data.inputs],
        "requests": [item.to_dict() for item in data.requests],
        "selections": [item.to_dict() for item in data.selections],
        "bindings": [item.to_dict() for item in data.bindings],
        "metadata": data.metadata.to_dict(),
        "imports": [item.to_dict() for item in data.imports],
    }


def _decode_data(value: dict) -> dict:
    return {
        "intent_fingerprint": value["intent_fingerprint"],
        "inputs": _array(value["inputs"], LogicalInput.from_dict),
        "requests": _array(value["requests"], RequestResolution.from_dict),
        "selections": _array(value["selections"], Selection.from_dict),
        "bindings": _array(value["bindings"], Binding.from_dict),
        "metadata": SnapshotMetadata.from_dict(value["metadata"]),
        "imports": _array(value["imports"], ImportRecord.from_dict),
    }


@dataclass(frozen=True)
class Snapshot:
    """A complete, self-contained definition for a fixed set of inputs."""

    inputs: tuple[LogicalInput, ...]
    requests: tuple[RequestResolution, ...]
    intent_fingerprint: str
    selections: tuple[Selection, ...] = ()
    bindings: tuple[Binding, ...] = ()
    metadata: SnapshotMetadata = field(default_factory=SnapshotMetadata)
    imports: tuple[ImportRecord, ...] = ()

    def __post_init__(self) -> None:
        _normalize_data(self, pinned=True)

    @cached_property
    def dataset_id(self) -> str:
        return dataset_id(self.inputs, self.bindings)

    def _identity_payload(self) -> dict:
        return {
            "schema": SNAPSHOT_SCHEMA,
            "canonicalization": CANONICALIZATION,
            "dataset_id": self.dataset_id,
            **_data_dict(self),
        }

    @cached_property
    def snapshot_id(self) -> str:
        return digest(SNAPSHOT_DOMAIN, self._identity_payload())

    def to_dict(self) -> dict:
        return {**self._identity_payload(), "snapshot_id": self.snapshot_id}

    @classmethod
    def from_dict(cls, value: object, *, expected_id: str | None = None) -> Snapshot:
        if isinstance(value, dict) and value.get("schema") == PENDING_SCHEMA:
            raise ValidationError("a pending resolution is not a snapshot")
        value = fields(value, _SNAPSHOT_FIELDS)
        if value["schema"] != SNAPSHOT_SCHEMA:
            raise ValidationError("unsupported snapshot schema")
        if value["canonicalization"] != CANONICALIZATION:
            raise ValidationError("unsupported snapshot canonicalization")

        declared_id = validate_digest(value["snapshot_id"], SNAPSHOT_DOMAIN)
        declared_dataset_id = validate_digest(value["dataset_id"], DATASET_DOMAIN)
        if expected_id is not None and declared_id != validate_digest(expected_id, SNAPSHOT_DOMAIN):
            raise ValidationError("snapshot ID differs from the expected ID")
        result = cls(**_decode_data(value))
        if declared_dataset_id != result.dataset_id:
            raise ValidationError("dataset ID mismatch")
        if declared_id != result.snapshot_id:
            raise ValidationError("snapshot ID mismatch")
        return result


def _pretty_json(value: dict) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")


def dumps_snapshot(value: Snapshot) -> bytes:
    """Encode a readable UTF-8 representation with canonical identifiers."""
    return _pretty_json(value.to_dict())


def loads_snapshot(data: str | bytes, *, expected_id: str | None = None) -> Snapshot:
    """Parse and recompute the supplied identifiers without modifying the data."""
    return Snapshot.from_dict(loads(data), expected_id=expected_id)


def read_snapshot(path: Path, *, expected_id: str | None = None) -> Snapshot:
    return loads_snapshot(Path(path).read_bytes(), expected_id=expected_id)


def write_snapshot(path: Path, value: Snapshot, *, overwrite: bool = False) -> None:
    atomic_write(Path(path), dumps_snapshot(value), overwrite=overwrite)
