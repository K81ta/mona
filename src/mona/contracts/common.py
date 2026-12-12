"""Operation scope, policy, project revisions, and independent completeness."""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TypeAlias

from mona.core.binding import Binding, validate_forest
from mona.core.canonical import (
    JSONValue,
    ValidationError,
    integer,
    placement_path,
    relative_path,
    text,
)
from mona.core.models import LogicalInput, Selection, validate_selections


class SelectorKind(StrEnum):
    SELECTION = "selection"
    LOGICAL_INPUT = "logical_input"
    INPUT = "input"
    PATH = "path"
    REQUEST = "request"
    RUN = "run"
    SAMPLE = "sample"
    REFERENCE_SET = "reference_set"


@dataclass(frozen=True, slots=True)
class Selector:
    kind: SelectorKind
    value: str

    def __post_init__(self) -> None:
        if not isinstance(self.kind, SelectorKind):
            raise ValidationError("Invalid operation selector kind")
        text(self.value)


@dataclass(frozen=True, slots=True)
class InputScope:
    """Select all inputs by default, or the union of includes minus excludes.

    Empty includes with all_inputs=False request an empty selection. Every
    explicit selector must resolve, including excludes. This DTO expresses
    user intent and does not represent an accidentally incomplete acquisition.
    """

    all_inputs: bool = True
    include: tuple[Selector, ...] = ()
    exclude: tuple[Selector, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.all_inputs, bool):
            raise ValidationError("all_inputs must be a boolean")
        if self.all_inputs and self.include:
            raise ValidationError("Explicit includes require all_inputs=False")
        for name in ("include", "exclude"):
            group = getattr(self, name)
            if not all(isinstance(selector, Selector) for selector in group):
                raise ValidationError("Invalid operation selector")
            if len(set(group)) != len(group):
                raise ValidationError("Duplicate operation selector")
            object.__setattr__(self, name, tuple(sorted(group, key=lambda s: (s.kind, s.value))))


@dataclass(frozen=True, slots=True)
class InputSet:
    """Concrete inputs with their Binding forest and Selection membership.

    Content can be absent here during resolution. Only Snapshot represents a
    complete set of fixed contents.
    """

    inputs: tuple[LogicalInput, ...]
    selections: tuple[Selection, ...] = ()
    bindings: tuple[Binding, ...] = ()

    def __post_init__(self) -> None:
        for name in ("inputs", "selections", "bindings"):
            object.__setattr__(self, name, tuple(getattr(self, name)))
        validate_forest(self.bindings, self.inputs)
        validate_selections(self.selections, self.inputs)


@dataclass(frozen=True, slots=True)
class ExecutionPolicy:
    offline: bool = False
    allow_download: bool = True
    use_private_cache: bool = True
    use_shared_pools: bool = True
    write_cache: bool = True
    allow_copy: bool = True
    allow_content_change: bool = False
    max_download_bytes: int | None = None
    allow_unknown_size: bool = False
    concurrency: int = 4

    def __post_init__(self) -> None:
        for name in (
            "offline",
            "allow_download",
            "use_private_cache",
            "use_shared_pools",
            "write_cache",
            "allow_copy",
            "allow_content_change",
            "allow_unknown_size",
        ):
            if not isinstance(getattr(self, name), bool):
                raise ValidationError(f"{name} must be a boolean")
        if self.max_download_bytes is not None:
            integer(self.max_download_bytes)
        if integer(self.concurrency) < 1:
            raise ValidationError("concurrency must be positive")

    @property
    def network_allowed(self) -> bool:
        return not self.offline

    @property
    def body_download_allowed(self) -> bool:
        return self.network_allowed and self.allow_download

    @property
    def cache_write_allowed(self) -> bool:
        return self.use_private_cache and self.write_cache


@dataclass(frozen=True, slots=True)
class ProjectFiles:
    """Environment paths for project state. Use an explicit root and basenames."""

    root: Path
    intent: str = "mona.toml"
    snapshot: str = "inputs.mona.json"
    pending: str = "mona.pending.json"

    def __post_init__(self) -> None:
        _absolute(self.root, "Project root")
        names = (self.intent, self.snapshot, self.pending)
        for name in names:
            if "/" in relative_path(name):
                raise ValidationError("Project definition filenames must be basenames")
        normalized = {_path_key(Path(name))[0] for name in names}
        if len(normalized) != len(names):
            raise ValidationError("Project definition filenames must be distinct")
        reserved = {".mona", ".git", "mona.lock"}
        if any(name in reserved or name.startswith(".mona-stage-") for name in normalized):
            raise ValidationError("Project definition filename is reserved")
        if not self.snapshot.endswith(".mona.json") or self.snapshot.casefold() == "mona.pending.json":
            raise ValidationError("Snapshot filename must end in .mona.json")

    @property
    def protected_paths(self) -> tuple[Path, ...]:
        names = (self.intent, self.snapshot, self.pending, "mona.lock", ".mona", ".git")
        return tuple(self.root / name for name in names)

    def validate_write_scopes(self, scopes: tuple[WriteScope, ...]) -> None:
        """Reject declared materialization writes overlapping metadata paths.

        This pure check covers identical paths and ancestor/descendant paths,
        including case and normalization aliases. Execution must also verify
        physical containment and symlink safety under its filesystem lock.
        """
        protected = tuple(_path_key(path) for path in self.protected_paths)
        for scope in scopes:
            if scope.purpose is not WritePurpose.MATERIALIZATION:
                continue
            for path in scope.paths:
                target = _path_key(scope.root / path)
                if any(_path_overlap(target, reserved) for reserved in protected):
                    raise ValidationError("Materialization write overlaps project metadata")


def _absolute(root: Path, label: str) -> None:
    if not isinstance(root, Path) or not root.is_absolute() or ".." in root.parts:
        raise ValidationError(f"{label} must be an absolute normalized path")


def _path_key(path: Path) -> tuple[str, ...]:
    return tuple(
        unicodedata.normalize("NFD", unicodedata.normalize("NFD", part).casefold())
        for part in path.parts
    )


def _path_overlap(left: tuple[str, ...], right: tuple[str, ...]) -> bool:
    size = min(len(left), len(right))
    return left[:size] == right[:size]


class WritePurpose(StrEnum):
    MATERIALIZATION = "materialization"
    PROJECT_METADATA = "project_metadata"
    STAGING = "staging"
    PLACEMENT_STAGING = "placement_staging"
    CONTENT_STORE = "content_store"


@dataclass(frozen=True, slots=True)
class WriteScope:
    """Environment root plus exact relative paths and a write purpose.

    recursive permits descendants of the listed paths. An empty path list
    authorizes no writes. Ports verify the live filesystem at execution.
    """

    root: Path
    paths: tuple[str, ...]
    recursive: bool = False
    purpose: WritePurpose = WritePurpose.MATERIALIZATION

    def __post_init__(self) -> None:
        _absolute(self.root, "Write scope root")
        if not isinstance(self.recursive, bool) or not isinstance(self.purpose, WritePurpose):
            raise ValidationError("Invalid write scope")
        validate_path = placement_path if self.purpose is WritePurpose.MATERIALIZATION else relative_path
        for path in self.paths:
            validate_path(path)
        if len({_path_key(Path(path)) for path in self.paths}) != len(self.paths):
            raise ValidationError("Duplicate write scope path")
        object.__setattr__(self, "paths", tuple(sorted(self.paths)))

    def permits(self, destination: Path) -> bool:
        _absolute(destination, "Write destination")
        for path in self.paths:
            allowed = self.root / path
            if destination == allowed or (self.recursive and destination.is_relative_to(allowed)):
                if self.purpose is WritePurpose.MATERIALIZATION:
                    try:
                        placement_path(destination.relative_to(self.root).as_posix())
                    except ValidationError:
                        return False
                return True
        return False


@dataclass(frozen=True, slots=True)
class ProjectRevision:
    """SHA-256 of the original bytes of each project file, or None if absent.

    Detects concurrent edits even when the semantic Intent fingerprint stays
    unchanged. These values are used for conditional writes.
    """

    intent_sha256: str | None
    snapshot_sha256: str | None
    pending_sha256: str | None

    def __post_init__(self) -> None:
        for digest in (self.intent_sha256, self.snapshot_sha256, self.pending_sha256):
            if digest is not None and (
                not isinstance(digest, str)
                or len(digest) != 64
                or any(c not in "0123456789abcdef" for c in digest)
            ):
                raise ValidationError("Project revision requires a lowercase SHA-256 digest")


class CompletenessStatus(StrEnum):
    COMPLETE = "complete"
    INCOMPLETE = "incomplete"
    UNKNOWN = "unknown"
    NOT_REQUESTED = "not_requested"


@dataclass(frozen=True, slots=True)
class Completeness:
    selection: CompletenessStatus = CompletenessStatus.UNKNOWN
    snapshot: CompletenessStatus = CompletenessStatus.UNKNOWN
    workspace: CompletenessStatus = CompletenessStatus.UNKNOWN
    integrity: CompletenessStatus = CompletenessStatus.NOT_REQUESTED
    public_restorability: CompletenessStatus = CompletenessStatus.NOT_REQUESTED


# These types describe JSON data only. Protocols must explicitly construct a
# public JSON projection instead of serializing arbitrary runtime objects.
JsonObject: TypeAlias = dict[str, JSONValue]
