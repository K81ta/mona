"""Per-environment placement observations, rediscovery, and release."""

from __future__ import annotations

import errno
import os
import secrets
import stat
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, replace
from enum import StrEnum
from hashlib import sha256
from pathlib import Path
from typing import BinaryIO

from mona.contracts.common import (
    ExecutionPolicy,
    InputSet,
    ProjectFiles,
    WriteScope,
    _path_key,
    _path_overlap,
)
from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError
from mona.contracts.storage import (
    InventoryEntry,
    LocatedContent,
    LookupStatus,
    Placement,
    RediscoveryRequest,
    RegistrationRequest,
    ReleasePlan,
    Storage,
    StorageTier,
    StoreQuery,
)
from mona.core.canonical import (
    ValidationError,
    _atomic_write_at,
    canonicalize,
    fields,
    loads,
)
from mona.core.file_lock import project_lock
from mona.core.intent import loads_intent
from mona.core.models import Content, LogicalInput
from mona.core.snapshot import Snapshot, loads_snapshot
from mona.core.state import (
    STATE_FILENAME,
    Availability,
    FileIdentity,
    Ownership,
    PlacementMethod,
    Verification,
    WorkspaceEntry,
    WorkspaceState,
    _directory,
    _open_regular,
    _parent_directory,
    _read_metadata,
)

from .inventory import inventory_from_entries, scoped_identity
from .journal import (
    PLACEMENT_JOURNAL,
    PROJECT_JOURNAL,
    RELEASE_JOURNAL,
    RESTORE_JOURNAL,
    _clear_journal,
    _ensure_clear,
    _journal_bytes,
    _journal_directory,
    _journal_payload,
    _read_journal,
    _write_journal,
)
from .locks import CopyLocks, directory_fd, is_durable_recovery_path
from .placement import _rename_noreplace

_RESTORE_SCHEMA = "mona.restore-transition/1"
_PLACEMENT_SCHEMA = "mona.placement-transition/1"
_PLACEMENT_BATCH_SCHEMA = "mona.placement-batch/1"
_PLACEMENT_RECORD_SCHEMA = "mona.placement-record/1"
_STAGE_DIRECTORY_SCHEMA = "mona.placement-stage-directory/1"
_STAGE_FILE_SCHEMA = "mona.placement-stage-file/1"
_STAGE_DISCARD = ".mona-stage-discard"
_RELEASE_SCHEMA = "mona.release-transition/1"
_BLOCK_SIZE = 1024 * 1024
_DEFAULT_POLICY = ExecutionPolicy()
_CONFLICT = {errno.EINVAL, errno.ENOTDIR, errno.ELOOP}
_BATCH_METHODS = {PlacementMethod.COPY, PlacementMethod.REFLINK, PlacementMethod.SYMLINK}
_OWNED_METHODS = _BATCH_METHODS | {PlacementMethod.HARDLINK}


class RecoveryKind(StrEnum):
    PRIVATE_CACHE = "private_cache"
    SHARED_POOL = "shared_pool"
    REGISTERED = "registered"
    WORKSPACE = "workspace"
    PUBLIC_SOURCE = "public_source"
    SEPARATE_PROVISION = "separate_provision"
    UNAVAILABLE = "unavailable"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class InputAssessment:
    entry: WorkspaceEntry
    requested: bool
    content: Content | None
    recovery: tuple[RecoveryKind, ...]
    moved: tuple[LocatedContent, ...] = ()

    @property
    def pinned(self) -> bool:
        return self.content is not None


@dataclass(frozen=True, slots=True)
class ContentChange:
    logical_input_id: str
    path: str
    expected: Content
    measured: Content
    available: tuple[LocatedContent, ...]
    diagnostic: Diagnostic


@dataclass(frozen=True, slots=True)
class _Observation:
    availability: Availability
    identity: FileIdentity | None = None
    measured: Content | None = None
    size: int | None = None


@dataclass(frozen=True, slots=True)
class _ReleaseItem:
    entry: WorkspaceEntry
    content: Content
    parked: str


def _identity(parent: int, name: str) -> FileIdentity:
    return FileIdentity.from_stat(os.stat(name, dir_fd=parent, follow_symlinks=False))


def _stage_name(name: object, prefix: str) -> bool:
    if not isinstance(name, str) or not name.startswith(prefix):
        return False
    suffix = name.removeprefix(prefix)
    return len(suffix) == 32 and all(char in "0123456789abcdef" for char in suffix)


def _optional_identity(parent: int, name: str) -> FileIdentity | None:
    try:
        return _identity(parent, name)
    except FileNotFoundError:
        return None


def _park(parent: int, name: str, parked: str, expected: FileIdentity) -> FileIdentity:
    _rename_noreplace(parent, name, parent, parked)
    actual = _identity(parent, parked)
    if not _same_node(expected, actual):
        try:
            _rename_noreplace(parent, parked, parent, name)
        except OSError as exc:
            raise OperationError(Diagnostic(
                ErrorCode.PATH_CONFLICT, "The destination is occupied and the external file remains parked",
            )) from exc
        finally:
            os.fsync(parent)
        raise OperationError(Diagnostic(ErrorCode.PATH_CONFLICT, "An external file replaced the destination"))
    os.fsync(parent)
    return actual


def _same_node(first: FileIdentity, second: FileIdentity) -> bool:
    # Link/rename operations change ctime even when the installed bytes are identical.
    return replace(first, ctime_ns=second.ctime_ns) == second


def _observe(
    root: int, path: str, *, verify: bool = False, trusted_link: FileIdentity | None = None,
) -> _Observation:
    try:
        with _parent_directory(root, path) as (parent, name):
            node = os.stat(name, dir_fd=parent, follow_symlinks=False)
            identity = FileIdentity.from_stat(node)
            linked = stat.S_ISLNK(node.st_mode) and identity == trusted_link
            if not stat.S_ISREG(node.st_mode) and not linked:
                return _Observation(Availability.CONFLICT, identity)
            if not verify:
                measured = os.stat(name, dir_fd=parent) if linked else node
                if not stat.S_ISREG(measured.st_mode):
                    return _Observation(Availability.CONFLICT, identity)
                return _Observation(Availability.AVAILABLE, identity, size=measured.st_size)
            flags = os.O_RDONLY | os.O_NONBLOCK | (0 if linked else os.O_NOFOLLOW)
            with os.fdopen(os.open(name, flags, dir_fd=parent), "rb") as stream:
                opened = os.fstat(stream.fileno())
                opened_identity = FileIdentity.from_stat(opened)
                if not stat.S_ISREG(opened.st_mode) or (not linked and identity != opened_identity):
                    return _Observation(Availability.UNKNOWN)
                h = sha256()
                size = 0
                while block := stream.read(_BLOCK_SIZE):
                    size += len(block)
                    if size > opened.st_size:
                        return _Observation(Availability.UNKNOWN)
                    h.update(block)
                if size != opened.st_size or FileIdentity.from_stat(os.fstat(stream.fileno())) != opened_identity:
                    return _Observation(Availability.UNKNOWN)
            with _parent_directory(root, path) as (current_parent, current_name):
                if (
                    _identity(current_parent, current_name) != identity
                    or FileIdentity.from_stat(os.stat(current_name, dir_fd=current_parent)) != opened_identity
                ):
                    return _Observation(Availability.UNKNOWN)
            return _Observation(Availability.AVAILABLE, identity, Content(h.hexdigest(), size), size)
    except FileNotFoundError:
        return _Observation(Availability.MISSING)
    except OSError as exc:
        return _Observation(Availability.CONFLICT if exc.errno in _CONFLICT else Availability.UNKNOWN)


def _state(root: int) -> WorkspaceState | None:
    with _journal_directory(root) as directory:
        raw = None if directory is None else _read_metadata(directory, STATE_FILENAME)
    return WorkspaceState.from_json(loads(raw)) if raw is not None else None


def _save(root: int, state: WorkspaceState, *, previous: WorkspaceState | None) -> None:
    if _state(root) != previous:
        raise OperationError(Diagnostic(ErrorCode.PROJECT_CHANGED, "Workspace state changed during the operation"))
    if state == previous:
        return
    with _journal_directory(root, create=True) as directory:
        if directory is None:
            raise ValidationError("Workspace state directory disappeared")
        raw = canonicalize(state.to_json()) + b"\n"
        _atomic_write_at(directory, STATE_FILENAME, raw, overwrite=previous is not None)


def _entries(state: WorkspaceState | None) -> dict[str, WorkspaceEntry]:
    return {entry.input_id: entry for entry in state.entries} if state is not None else {}


def _known_link(entry: WorkspaceEntry | None) -> FileIdentity | None:
    if entry is not None and entry.ownership is Ownership.MONA and entry.placement is PlacementMethod.SYMLINK:
        return entry.file_identity
    return None


def _entry(
    root: int, item: LogicalInput, saved: WorkspaceEntry | None, *, verify: bool,
) -> tuple[WorkspaceEntry, Content | None]:
    same_path = saved if saved is not None and saved.path == item.path else None
    link = _known_link(same_path)
    seen = _observe(root, item.path, verify=verify, trusted_link=link)
    current = seen.identity is not None and same_path is not None and seen.identity == same_path.file_identity
    result = Verification.UNKNOWN
    kind = None
    owner = Ownership.UNKNOWN
    if seen.availability is Availability.MISSING:
        result = Verification.NOT_CHECKED
    if seen.availability is Availability.AVAILABLE:
        kind = same_path.placement if current else PlacementMethod.EXISTING
        owner = same_path.ownership if current else Ownership.UNKNOWN
        result = Verification.NOT_CHECKED
        if seen.measured is not None and item.content is not None:
            result = Verification.VERIFIED if seen.measured == item.content else Verification.MISMATCH
        elif item.content is not None and seen.size is not None and seen.size != item.content.size:
            result = Verification.MISMATCH
    if saved is not None and saved.released:
        return WorkspaceEntry(item.id, item.path, seen.availability, result, released=True), seen.measured
    return WorkspaceEntry(item.id, item.path, seen.availability, result, owner, kind, False, seen.identity), seen.measured


def _under_root(path: Path, expected_sizes: set[int]) -> Iterator[tuple[Path, Content]]:
    with _directory(path) as root:
        def scan(directory: int, prefix: str) -> Iterator[tuple[Path, Content]]:
            for name in sorted(os.listdir(directory)):
                relative = f"{prefix}/{name}" if prefix else name
                try:
                    mode = os.stat(name, dir_fd=directory, follow_symlinks=False)
                    if stat.S_ISDIR(mode.st_mode):
                        with _directory(name, parent=directory) as child:
                            yield from scan(child, relative)
                    elif stat.S_ISREG(mode.st_mode) and mode.st_size in expected_sizes:
                        walked = _observe(root, relative, verify=True)
                        if walked.measured is not None:
                            yield path / relative, walked.measured
                except OSError:
                    continue

        yield from scan(root, "")


def _selected(snapshot: Snapshot, ids: tuple[str, ...] | None) -> tuple[LogicalInput, ...]:
    if ids is None:
        return snapshot.inputs
    wanted = set(ids)
    known = {item.id for item in snapshot.inputs}
    if len(wanted) != len(ids) or not wanted <= known:
        raise OperationError(Diagnostic(ErrorCode.TARGET_NOT_FOUND, "The Workspace operation includes an unknown or repeated Logical Input"))
    return tuple(item for item in snapshot.inputs if item.id in wanted)


def _placement_state(
    previous: WorkspaceState | None, entry: WorkspaceEntry, snapshot_id: str | None,
) -> WorkspaceState:
    remaining = {
        prior.input_id: prior for prior in _entries(previous).values()
        if prior.input_id != entry.input_id and prior.path != entry.path
    }
    identity = entry.file_identity
    if identity is not None and entry.placement is PlacementMethod.HARDLINK:
        remaining = {
            input_id: replace(prior, file_identity=identity)
            if prior.placement is PlacementMethod.HARDLINK
            and prior.file_identity is not None
            and _same_node(prior.file_identity, identity)
            else prior
            for input_id, prior in remaining.items()
        }
    return WorkspaceState(snapshot_id, (*remaining.values(), entry))


@dataclass(frozen=True, slots=True)
class _PlacementRecord:
    entry: WorkspaceEntry
    content: Content

    def to_json(self) -> dict:
        return {"entry": self.entry.to_json(), "content": self.content.to_dict()}

    @classmethod
    def from_json(cls, payload: object) -> _PlacementRecord:
        data = fields(payload, {"entry", "content"})
        entry = WorkspaceEntry.from_json(data["entry"])
        if entry.file_identity is None or entry.verification is not Verification.VERIFIED:
            raise ValidationError("Invalid Workspace placement record")
        if entry.placement is PlacementMethod.EXISTING:
            if entry.ownership is not Ownership.UNKNOWN:
                raise ValidationError("Existing Workspace files cannot confer managed ownership")
        elif entry.placement not in _BATCH_METHODS or entry.ownership is not Ownership.MONA:
            raise ValidationError("Invalid managed Workspace placement")
        return cls(entry, Content.from_dict(data["content"]))

    def recovered(self, root: int) -> WorkspaceEntry | None:
        entry = self.entry
        current = _observe(root, entry.path)
        if current.identity is None or not _same_node(entry.file_identity, current.identity):
            return None
        trusted = current.identity if entry.placement is PlacementMethod.SYMLINK else None
        measured = _observe(root, entry.path, verify=True, trusted_link=trusted)
        if measured.measured == self.content and measured.identity == current.identity:
            return replace(entry, file_identity=current.identity)
        return None


def _apply_placements(
    root: int, previous: WorkspaceState | None, snapshot_id: str | None, entries: Iterable[WorkspaceEntry],
) -> None:
    current = _entries(previous)
    by_path = {entry.path: entry.input_id for entry in current.values()}
    changed = False
    for entry in entries:
        if existing := current.pop(entry.input_id, None):
            by_path.pop(existing.path)
        if owner := by_path.get(entry.path):
            current.pop(owner)
        current[entry.input_id] = entry
        by_path[entry.path] = entry.input_id
        changed = True
    if changed:
        _save(root, WorkspaceState(snapshot_id, tuple(current.values())), previous=previous)


class _OwnedStage:
    """An operation's private staging path and the one file it may reclaim."""

    def __init__(
        self, path: Path, parent: FileIdentity, directory: FileIdentity, batch: _WorkspacePlacementBatch | None = None,
    ) -> None:
        self.path = path
        self.parent = parent
        self.directory = directory
        self.batch = batch
        self.file: FileIdentity | None = None

    def to_json(self) -> dict:
        return {"path": str(self.path), "parent": self.parent.to_json(), "directory": self.directory.to_json()}

    @classmethod
    def from_json(cls, payload: object) -> _OwnedStage:
        row = fields(payload, {"path", "parent", "directory"})
        path = Path(row["path"])
        if not path.is_absolute() or ".." in path.parts or not _stage_name(path.name, ".mona-stage-"):
            raise ValidationError("Invalid Workspace staging directory")
        return cls(path, _stage_identity(row["parent"]), _stage_identity(row["directory"]))

    def record_file(self, identity: FileIdentity) -> None:
        assert self.batch is not None
        self.batch._append_frame(_STAGE_FILE_SCHEMA, {"path": str(self.path), "file": identity.to_json()})
        self.file = identity

    @contextmanager
    def _open(self) -> Iterator[tuple[int, int] | None]:
        with ExitStack() as stack:
            try:
                parent = stack.enter_context(directory_fd(self.path.parent))
                if not _same_inode(self.parent, FileIdentity.from_stat(os.fstat(parent))):
                    yield None
                    return
                directory = stack.enter_context(_directory(self.path.name, parent=parent))
            except FileNotFoundError:
                yield None
                return
            except OSError as exc:
                if exc.errno in _CONFLICT:
                    yield None
                    return
                raise
            info = os.fstat(directory)
            if (
                _same_inode(self.directory, FileIdentity.from_stat(info))
                and info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o700
            ):
                yield parent, directory
            else:
                yield None

    def _discard(self, directory: int) -> bool:
        existing = _optional_identity(directory, "file")
        isolated = _optional_identity(directory, _STAGE_DISCARD)
        if existing is None and isolated is None:
            return True
        owned = self.file
        if owned is None:
            return False
        if isolated is None and existing is not None and _same_inode(owned, existing):
            _rename_noreplace(directory, "file", directory, _STAGE_DISCARD)
            isolated = _optional_identity(directory, _STAGE_DISCARD)
            if isolated is None or not _same_inode(owned, isolated):
                if isolated is not None:
                    try:
                        _rename_noreplace(directory, _STAGE_DISCARD, directory, "file")
                    except FileExistsError:
                        pass
                return False
            os.fsync(directory)
            existing = None
        if isolated is not None and _same_inode(owned, isolated):
            os.unlink(_STAGE_DISCARD, dir_fd=directory)
            os.fsync(directory)
        return existing is None and _optional_identity(directory, _STAGE_DISCARD) is None

    def owns_file(self, identity: FileIdentity) -> bool:
        return self.file is not None and _same_inode(self.file, identity)

    def discard_file(self) -> bool:
        with self._open() as opened:
            return opened is not None and self._discard(opened[1])

    def cleanup(self) -> None:
        with self._open() as opened:
            if opened is None:
                return
            parent, directory = opened
            if not self._discard(directory) or os.listdir(directory):
                return
            if not _same_inode(self.directory, _optional_identity(parent, self.path.name)):
                return
            try:
                os.rmdir(self.path.name, dir_fd=parent)
                os.fsync(parent)
            except OSError as exc:
                if exc.errno not in {errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST}:
                    raise


def _same_inode(expected: FileIdentity, actual: FileIdentity | None) -> bool:
    return actual is not None and (expected.device, expected.inode) == (actual.device, actual.inode)


def _stage_identity(payload: object) -> FileIdentity:
    return FileIdentity(**fields(payload, {"device", "inode", "size", "mtime_ns", "ctime_ns"}))


class _WorkspacePlacementBatch:
    """Keep a durable intent for each publication and checkpoint Workspace once."""

    def __init__(self, root: int, snapshot_id: str | None, stack: ExitStack) -> None:
        self.root = root
        self.snapshot_id = snapshot_id
        self._stack = stack
        self._previous = _state(root)
        self._base_entries = _entries(self._previous)
        self._prepared: dict[str, _PlacementRecord] = {}
        self._recorded: dict[str, WorkspaceEntry] = {}
        self._paths: set[str] = set()
        self._journal: BinaryIO | None = None
        self._journal_parent: int | None = None
        self._journal_identity: FileIdentity | None = None
        self._frames: list[bytes] = []
        self._failed = False

    def _append(self, record: _PlacementRecord) -> None:
        entry = record.entry
        if entry.input_id in self._prepared or entry.path in self._paths:
            raise ValidationError("Duplicate placement journal destination")
        self._append_frame(_PLACEMENT_RECORD_SCHEMA, record.to_json())
        self._prepared[entry.input_id] = record
        self._paths.add(entry.path)

    @contextmanager
    def track_stage(self, path: Path, parent_fd: int, stage_fd: int) -> Iterator[_OwnedStage]:
        stage = _OwnedStage(
            path, FileIdentity.from_stat(os.fstat(parent_fd)), FileIdentity.from_stat(os.fstat(stage_fd)), self,
        )
        self._append_frame(_STAGE_DIRECTORY_SCHEMA, stage.to_json())
        try:
            yield stage
        finally:
            try:
                stage.cleanup()
            except OSError:
                self._failed = True
                raise

    def _append_frame(self, schema: str, value: dict) -> None:
        if self._failed:
            raise _placement_recovery_required()
        self._failed = True
        _ensure_clear(self.root, RELEASE_JOURNAL, RESTORE_JOURNAL)
        if self._journal is None:
            _ensure_clear(self.root, PLACEMENT_JOURNAL)
            header = _journal_bytes(_PLACEMENT_BATCH_SCHEMA, {"snapshot_id": self.snapshot_id})
            _write_journal(self.root, PLACEMENT_JOURNAL, header)
            self._frames.append(header)
            self._journal_parent = self._stack.enter_context(_journal_directory(self.root))
            if self._journal_parent is None:
                raise ValidationError("The Workspace journal directory disappeared")
            descriptor = os.open(
                PLACEMENT_JOURNAL, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=self._journal_parent,
            )
            self._journal = self._stack.enter_context(os.fdopen(descriptor, "ab", buffering=0))
            observed = os.fstat(descriptor)
            if not stat.S_ISREG(observed.st_mode) or observed.st_nlink != 1 or observed.st_size != len(header):
                raise _placement_recovery_required()
            self._journal_identity = FileIdentity.from_stat(observed)
        parent, previous = self._journal_parent, self._journal_identity
        if parent is None or previous is None or _optional_identity(parent, PLACEMENT_JOURNAL) != previous:
            raise _placement_recovery_required()
        frame = _journal_bytes(schema, value)
        if self._journal.write(frame) != len(frame):
            raise _placement_recovery_required()
        descriptor = self._journal.fileno()
        os.fsync(descriptor)
        observed = os.fstat(descriptor)
        if observed.st_size != int(previous.size) + len(frame) or observed.st_nlink != 1:
            raise _placement_recovery_required()
        self._journal_identity = FileIdentity.from_stat(observed)
        self._frames.append(frame)
        self._failed = False

    def prepare_placement(self, placement: Placement, staged_identity: FileIdentity) -> None:
        if placement.method not in _BATCH_METHODS or placement.content is None:
            raise ValidationError("Managed placement needs fixed Content and an independent placement method")
        if _observe(self.root, placement.path).availability is not Availability.MISSING:
            raise OperationError(Diagnostic(ErrorCode.PATH_CONFLICT, "The destination appeared before placement"))
        entry = WorkspaceEntry(
            placement.logical_input_id, placement.path, Availability.AVAILABLE, Verification.VERIFIED,
            Ownership.MONA, placement.method, file_identity=staged_identity,
        )
        self._append(_PlacementRecord(entry, placement.content))

    def record_placement(self, placement: Placement, file_identity: FileIdentity) -> None:
        record = self._prepared.get(placement.logical_input_id)
        if record is None or (
            record.entry.path, record.entry.placement, record.content
        ) != (placement.path, placement.method, placement.content):
            raise ValidationError("Placement does not match the staged journal")
        entry = record.entry
        if not _same_node(entry.file_identity, file_identity):
            raise ValidationError("Installed file does not match the staged node")
        with _parent_directory(self.root, entry.path) as (parent, name):
            if _identity(parent, name) != file_identity:
                raise OperationError(Diagnostic(ErrorCode.PATH_CONFLICT, "The installed file changed before recording"))
        self._recorded[entry.input_id] = replace(entry, file_identity=file_identity)

    def restore_existing(self, placement: Placement, file_identity: FileIdentity) -> bool:
        prior = self._base_entries.get(placement.logical_input_id)
        if prior is None or not prior.released:
            return False
        current = _observe(self.root, placement.path, verify=True)
        if placement.content is None or current.measured != placement.content or current.identity != file_identity:
            raise OperationError(Diagnostic(ErrorCode.PATH_CONFLICT, "The existing file changed before restoration"))
        entry = WorkspaceEntry(
            placement.logical_input_id, placement.path, Availability.AVAILABLE, Verification.VERIFIED,
            placement=PlacementMethod.EXISTING, file_identity=file_identity,
        )
        self._append(_PlacementRecord(entry, placement.content))
        self._recorded[entry.input_id] = entry
        return True

    def _require_original_journal(self) -> None:
        with _journal_directory(self.root) as parent:
            if parent is None or self._journal_parent is None or not os.path.samestat(
                os.fstat(parent), os.fstat(self._journal_parent),
            ) or _optional_identity(parent, PLACEMENT_JOURNAL) != self._journal_identity:
                raise _placement_recovery_required()

    def commit(self) -> None:
        if self._failed:
            raise _placement_recovery_required()
        if self._journal is None:
            return
        raw = b"".join(self._frames)
        self._require_original_journal()
        if _read_journal(self.root, PLACEMENT_JOURNAL) != raw:
            raise _placement_recovery_required()
        published = (
            self._recorded.get(key) or record.recovered(self.root)
            for key, record in self._prepared.items()
        )
        _apply_placements(self.root, self._previous, self.snapshot_id, (entry for entry in published if entry))
        self._require_original_journal()
        _clear_journal(self.root, PLACEMENT_JOURNAL, raw)


def _placement_recovery_required() -> OperationError:
    return OperationError(Diagnostic(ErrorCode.RECOVERY_REQUIRED, "The Workspace placement journal needs recovery"))


def _recover_placement_batch(root: int, raw: bytes) -> None:
    # The header is atomically committed before records are appended. A final
    # line without a terminator can be discarded because placement follows a
    # successful fsync of the complete record.
    header, separator, body = raw.partition(b"\n")
    if not separator:
        raise ValidationError("Workspace placement journal header is incomplete")
    records = body.split(b"\n")[:-1]
    payload = fields(_journal_payload(_PLACEMENT_BATCH_SCHEMA, header), {"snapshot_id"})
    WorkspaceState(payload["snapshot_id"])
    pending = []
    stages: dict[Path, _OwnedStage] = {}
    for record in records:
        frame = fields(loads(record), {"schema", "payload", "digest"})
        schema = frame["schema"]
        if schema == _PLACEMENT_RECORD_SCHEMA:
            pending.append(_PlacementRecord.from_json(_journal_payload(schema, record)))
        elif schema == _STAGE_DIRECTORY_SCHEMA:
            stage = _OwnedStage.from_json(_journal_payload(schema, record))
            if stage.path in stages:
                raise ValidationError("Duplicate Workspace staging directory")
            stages[stage.path] = stage
        elif schema == _STAGE_FILE_SCHEMA:
            staged = fields(_journal_payload(schema, record), {"path", "file"})
            stage = stages.get(Path(staged["path"]))
            if stage is None:
                raise ValidationError("Workspace staged file lacks a directory record")
            stage.file = _stage_identity(staged["file"])
        else:
            raise ValidationError("Unknown Workspace placement journal record")
    if len({record.entry.input_id for record in pending}) != len(pending) or (
        len({record.entry.path for record in pending}) != len(pending)
    ):
        raise ValidationError("Duplicate Workspace placement journal record")
    recovered = (record.recovered(root) for record in pending)
    _apply_placements(root, _state(root), payload["snapshot_id"], (entry for entry in recovered if entry is not None))
    for stage in stages.values():
        stage.cleanup()
    _clear_journal(root, PLACEMENT_JOURNAL, raw)


def _protect_copy(path: Path, identity: FileIdentity | None, guards: CopyLocks | None) -> bool:
    return is_durable_recovery_path(path) and (
        guards is None or (identity is not None and guards.acquire(path, shared=True, expected=identity))
    )


class WorkspaceEngine:
    """Keep local-policy evidence distinct from portable definitions and bytes."""

    def __init__(
        self, storage: Storage | None = None, *,
        publicly_recoverable: Callable[[LogicalInput], bool] | None = None,
    ) -> None:
        self.storage = storage
        self.publicly_recoverable = publicly_recoverable

    def state(self, target: Path) -> WorkspaceState | None:
        try:
            with _directory(target) as root:
                _ensure_clear(root, PLACEMENT_JOURNAL, RELEASE_JOURNAL, RESTORE_JOURNAL)
                return _state(root)
        except FileNotFoundError:
            return None

    @contextmanager
    def mutation(self, target: Path, *, project: ProjectFiles | None = None) -> Iterator[None]:
        project_root = project.root if project is not None else target
        with ExitStack() as stack:
            stack.enter_context(project_lock(project_root))
            project_fd = stack.enter_context(_directory(project_root))
            _ensure_clear(project_fd, PROJECT_JOURNAL, RELEASE_JOURNAL, RESTORE_JOURNAL)
            if target != project_root and target.is_dir() and not os.path.samefile(target, project_root):
                stack.enter_context(project_lock(target))
            self.recover_placements(target)
            yield

    @contextmanager
    def placement_batch(self, target: Path, snapshot_id: str | None) -> Iterator[_WorkspacePlacementBatch]:
        with project_lock(target), ExitStack() as stack, _directory(target) as root:
            batch = _WorkspacePlacementBatch(root, snapshot_id, stack)
            yield batch
            batch.commit()

    def inspect(
        self, files: ProjectFiles, snapshot: Snapshot, *,
        logical_input_ids: tuple[str, ...] | None = None, verify: bool = False,
    ) -> WorkspaceState:
        items = _selected(snapshot, logical_input_ids)
        files.validate_write_scopes((WriteScope(files.root, tuple(item.path for item in items)),))
        with project_lock(files.root, write=False), _directory(files.root) as root:
            _ensure_clear(root, PROJECT_JOURNAL, PLACEMENT_JOURNAL, RELEASE_JOURNAL, RESTORE_JOURNAL)
            saved = _entries(_state(root))
            return WorkspaceState(snapshot.snapshot_id, tuple(
                _entry(root, item, saved.get(item.id), verify=verify)[0] for item in items
            ))

    def rebuild(self, files: ProjectFiles, snapshot: Snapshot, *, verify: bool = False) -> WorkspaceState:
        files.validate_write_scopes((WriteScope(files.root, tuple(item.path for item in snapshot.inputs)),))
        with self.mutation(files.root, project=files), _directory(files.root) as root:
            previous = _state(root)
            saved = _entries(previous)
            result = WorkspaceState(snapshot.snapshot_id, tuple(
                _entry(root, item, saved.get(item.id), verify=verify)[0] for item in snapshot.inputs
            ))
            current_ids = {entry.input_id for entry in result.entries}
            current_paths = {entry.path for entry in result.entries}
            carry = tuple(
                entry for entry in saved.values()
                if entry.input_id not in current_ids and entry.path not in current_paths and entry.released
            )
            _save(root, WorkspaceState(result.snapshot_id, (*result.entries, *carry)), previous=previous)
            return result

    def _lookup(
        self, queries: tuple[StoreQuery, ...], policy: ExecutionPolicy, *, release: bool = False,
    ) -> dict[str, tuple[LocatedContent, ...]]:
        if not queries or self.storage is None:
            return {}
        find = getattr(self.storage, "find_recovery", self.storage.find) if release else self.storage.find
        return {row.key: row.locations for row in find(queries, policy=policy)}

    def _verified(self, location: LocatedContent, expected: Content) -> bool:
        if self.storage is None or location.status in {LookupStatus.MISSING, LookupStatus.UNAVAILABLE}:
            return False
        try:
            result = self.storage.verify(location, expected=expected)
        except OSError:
            return False
        return (
            result.expected == expected and result.availability is Availability.AVAILABLE
            and result.verification is Verification.VERIFIED and result.measured == expected
        )

    def rediscover(self, request: RediscoveryRequest, *, policy: ExecutionPolicy) -> tuple[LocatedContent, ...]:
        pins = {content.id: content for content in request.expected}
        sizes = {content.size for content in pins.values()}
        if not sizes:
            return ()
        queries = tuple(StoreQuery(key, content) for key, content in sorted(pins.items()))
        matches = {}
        for key, locations in self._lookup(queries, policy).items():
            if key in pins:
                for location in locations:
                    if self._verified(location, pins[key]):
                        matches[(key, location.path)] = replace(
                            location, status=LookupStatus.VERIFIED_RECORD, content=pins[key],
                        )
        for path in sorted({Path(path).absolute() for path in request.files}):
            try:
                with _directory(path.parent) as root:
                    info = os.stat(path.name, dir_fd=root, follow_symlinks=False)
                    if stat.S_ISREG(info.st_mode) and info.st_size in sizes:
                        observation = _observe(root, path.name, verify=True)
                        if observation.measured is not None and observation.measured.id in pins:
                            key = observation.measured.id
                            matches.setdefault((key, path), LocatedContent(
                                path, StorageTier.REGISTERED, LookupStatus.VERIFIED_RECORD, observation.measured,
                            ))
            except OSError:
                continue
        for path in sorted({Path(path).absolute() for path in request.roots}):
            try:
                for found, content in _under_root(path, sizes):
                    if content.id in pins:
                        matches.setdefault((content.id, found), LocatedContent(
                            found, StorageTier.REGISTERED, LookupStatus.VERIFIED_RECORD, content,
                        ))
            except OSError:
                continue
        return tuple(matches[key] for key in sorted(matches))

    def reassociate(self, expected: Content, path: Path) -> LocatedContent:
        """Register relocated bytes without changing their logical layout."""
        absolute = Path(path).absolute()
        with _directory(absolute.parent) as root:
            seen = _observe(root, absolute.name, verify=True)
        if seen.measured != expected:
            raise OperationError(Diagnostic(ErrorCode.CONTENT_MISMATCH, "The relocated file does not match the fixed Content"))
        if self.storage is None:
            return LocatedContent(absolute, StorageTier.REGISTERED, LookupStatus.VERIFIED_RECORD, expected)
        inventory = inventory_from_entries((InventoryEntry(absolute.name, expected),))
        matches = self.storage.register(RegistrationRequest(absolute.parent, inventory))
        if len(matches) != 1 or matches[0].content != expected:
            raise OperationError(Diagnostic(ErrorCode.CONTENT_MISMATCH, "The relocated file did not register with the fixed Content"))
        return matches[0]

    def assess(
        self, files: ProjectFiles, inputs: InputSet, *, policy: ExecutionPolicy = _DEFAULT_POLICY,
        requested_ids: frozenset[str] | None = None, verify: bool = False,
        rediscovered: tuple[LocatedContent, ...] = (),
    ) -> tuple[InputAssessment, ...]:
        files.validate_write_scopes((WriteScope(files.root, tuple(item.path for item in inputs.inputs)),))
        queries = tuple(StoreQuery(item.id, item.content) for item in inputs.inputs if item.content is not None)
        located = self._lookup(queries, policy)
        explicit = defaultdict(list)
        for location in rediscovered:
            if location.content is not None and location.status is LookupStatus.VERIFIED_RECORD:
                explicit[location.content.id].append(location)
        result = []
        with project_lock(files.root, write=False), _directory(files.root) as root:
            _ensure_clear(root, PROJECT_JOURNAL, PLACEMENT_JOURNAL, RELEASE_JOURNAL, RESTORE_JOURNAL)
            saved = _entries(_state(root))
            for item in inputs.inputs:
                observation, _ = _entry(root, item, saved.get(item.id), verify=verify)
                locations = located.get(item.id, ()) + tuple(explicit[item.content.id] if item.content else ())
                available = tuple(
                    location for location in locations
                    if location.status in {LookupStatus.VERIFIED_RECORD, LookupStatus.NEEDS_VERIFICATION}
                    and location.path != files.root / item.path
                )
                kinds = {
                    RecoveryKind(location.tier.value) for location in available
                    if location.tier is not StorageTier.STAGING
                }
                if any(location.status is LookupStatus.UNAVAILABLE for location in locations):
                    kinds.add(RecoveryKind.UNKNOWN)
                if any(source.provider != "local" for source in item.sources):
                    kinds.add(RecoveryKind.PUBLIC_SOURCE if policy.body_download_allowed else RecoveryKind.UNAVAILABLE)
                elif not kinds:
                    kinds.add(RecoveryKind.SEPARATE_PROVISION)
                result.append(InputAssessment(
                    observation, requested_ids is None or item.id in requested_ids, item.content,
                    tuple(sorted(kinds)), tuple(
                        loc for loc in available
                        if observation.availability is Availability.MISSING
                        and loc.tier in {StorageTier.REGISTERED, StorageTier.WORKSPACE}
                    ),
                ))
        return tuple(result)

    def diagnose_change(
        self, files: ProjectFiles, snapshot: Snapshot, logical_input_id: str, *,
        policy: ExecutionPolicy = _DEFAULT_POLICY, rediscovered: tuple[LocatedContent, ...] = (),
    ) -> ContentChange | None:
        item, = _selected(snapshot, (logical_input_id,))
        files.validate_write_scopes((WriteScope(files.root, (item.path,)),))
        with project_lock(files.root, write=False), _directory(files.root) as root:
            _ensure_clear(root, PROJECT_JOURNAL, PLACEMENT_JOURNAL, RELEASE_JOURNAL, RESTORE_JOURNAL)
            saved = _entries(_state(root))
            _, measured = _entry(root, item, saved.get(item.id), verify=True)
            if measured is None or measured == item.content:
                return None
            correct = {}
            for alternate in snapshot.inputs:
                if alternate.id != item.id and alternate.content == item.content:
                    seen = _observe(root, alternate.path, verify=True, trusted_link=_known_link(saved.get(alternate.id)))
                    if seen.measured == item.content:
                        path = files.root / alternate.path
                        correct[path] = LocatedContent(path, StorageTier.WORKSPACE, LookupStatus.VERIFIED_RECORD, item.content)
        locations = self._lookup((StoreQuery(item.id, item.content),), policy).get(item.id, ())
        for location in locations:
            if location.path != files.root / item.path and self._verified(location, item.content):
                correct[location.path] = replace(location, status=LookupStatus.VERIFIED_RECORD, content=item.content)
        for location in rediscovered:
            if location.path != files.root / item.path and self._verify_explicit(location, item.content):
                correct[location.path] = location
        message = (
            f"Expected {item.content.size} bytes and SHA-256 {item.content.sha256}. "
            f"measured {measured.size} bytes and SHA-256 {measured.sha256}. "
            "Restore the pinned Content or explicitly adopt the measured Content."
        )
        return ContentChange(
            item.id, item.path, item.content, measured, tuple(correct[path] for path in sorted(correct)),
            Diagnostic(ErrorCode.CONTENT_MISMATCH, message, logical_input_id=item.id),
        )

    @staticmethod
    def _restore_item(files: ProjectFiles, snapshot: Snapshot, logical_input_id: str, backup: str) -> LogicalInput:
        item, = _selected(snapshot, (logical_input_id,))
        files.validate_write_scopes((
            WriteScope(files.root, (item.path,)), WriteScope(files.root, (backup,)),
        ))
        key = _path_key(Path(backup))
        if any(_path_overlap(key, _path_key(Path(row.path))) for row in snapshot.inputs):
            raise OperationError(Diagnostic(ErrorCode.PATH_CONFLICT, "The backup path overlaps a Snapshot placement."))
        return item

    @staticmethod
    @contextmanager
    def _restore_target(root: int, item: LogicalInput, backup: str):
        original = _observe(root, item.path, verify=True)
        if original.availability is Availability.CONFLICT:
            raise OperationError(Diagnostic(ErrorCode.PATH_CONFLICT, "The repair target is not an independent file."))
        if original.measured is None or original.measured == item.content:
            raise OperationError(Diagnostic(ErrorCode.CONTENT_MISMATCH, "No measurable modified file requires this restoration."))
        if _observe(root, backup).availability is not Availability.MISSING:
            raise OperationError(Diagnostic(ErrorCode.PATH_CONFLICT, "The explicit backup path is occupied."))
        with _parent_directory(root, item.path) as (parent, _), _parent_directory(root, backup) as (backup_dir, _):
            if os.fstat(parent).st_dev != os.fstat(backup_dir).st_dev:
                raise ValidationError("The explicit backup must be on the same filesystem as the placement")
            yield original, parent

    def plan_restore(self, files: ProjectFiles, snapshot: Snapshot, logical_input_id: str, *, backup: str) -> None:
        """Validate the repair destination and backup without changing the workspace."""
        item = self._restore_item(files, snapshot, logical_input_id, backup)
        with project_lock(files.root, write=False), _directory(files.root) as root:
            _ensure_clear(root, PROJECT_JOURNAL, PLACEMENT_JOURNAL, RELEASE_JOURNAL, RESTORE_JOURNAL)
            self._current_snapshot(root, files, snapshot.snapshot_id)
            with self._restore_target(root, item, backup):
                pass

    def restore_pinned(
        self, files: ProjectFiles, snapshot: Snapshot, logical_input_id: str, source: Path, *, backup: str,
        expected_modified: Content | None = None,
    ) -> WorkspaceState:
        """Keep the modified bytes at an explicit backup path and install the pin."""
        item = self._restore_item(files, snapshot, logical_input_id, backup)
        with self.mutation(files.root, project=files), _directory(files.root) as root:
            self._current_snapshot(root, files, snapshot.snapshot_id)
            with self._restore_target(root, item, backup) as (original, parent):
                if expected_modified is not None and original.measured != expected_modified:
                    raise OperationError(Diagnostic(
                        ErrorCode.PROJECT_CHANGED, "The modified file changed while repair was being prepared.",
                        logical_input_id=logical_input_id,
                    ))
                staged = ".mona-stage-restore-" + secrets.token_hex(16)
                parked = ".mona-stage-restore-" + secrets.token_hex(16)
                identity = self._stage_restore(parent, staged, Path(source).absolute(), item.content)
                old = WorkspaceEntry(
                    item.id, item.path, Availability.AVAILABLE, Verification.MISMATCH, file_identity=original.identity,
                )
                new = replace(old, verification=Verification.VERIFIED, ownership=Ownership.MONA,
                              placement=PlacementMethod.COPY, file_identity=identity)
                raw = _journal_bytes(_RESTORE_SCHEMA, {
                    "snapshot_id": snapshot.snapshot_id, "backup": backup, "staged": staged, "parked": parked,
                    "old": old.to_json(), "new": new.to_json(), "modified": original.measured.to_dict(),
                })
                try:
                    _write_journal(root, RESTORE_JOURNAL, raw)
                except Exception:
                    if _read_journal(root, RESTORE_JOURNAL) is None:
                        os.unlink(staged, dir_fd=parent)
                    raise
            return self._finish_restore(root, files, raw)

    @staticmethod
    def _stage_restore(parent: int, name: str, source: Path, content: Content) -> FileIdentity:
        complete = False
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
        try:
            with (
                os.fdopen(fd, "wb") as output,
                _directory(source.parent) as directory,
                _open_regular(directory, source.name) as (stream, info),
            ):
                digest = sha256()
                count = 0
                if info.st_size != content.size:
                    raise OperationError(Diagnostic(ErrorCode.CONTENT_MISMATCH, "The restoration source has the wrong size"))
                while block := stream.read(_BLOCK_SIZE):
                    count += len(block)
                    if count > content.size:
                        break
                    digest.update(block)
                    output.write(block)
                if Content(digest.hexdigest(), count) != content:
                    raise OperationError(Diagnostic(ErrorCode.CONTENT_MISMATCH, "The restoration source differs from the Content pin"))
                output.flush()
                os.fsync(output.fileno())
                identity = FileIdentity.from_stat(os.fstat(output.fileno()))
            os.fsync(parent)
            complete = True
            return identity
        finally:
            if not complete:
                os.unlink(name, dir_fd=parent)

    def recover_restore(self, files: ProjectFiles) -> WorkspaceState | None:
        with project_lock(files.root), _directory(files.root) as root:
            _ensure_clear(root, PROJECT_JOURNAL, PLACEMENT_JOURNAL, RELEASE_JOURNAL)
            raw = _read_journal(root, RESTORE_JOURNAL)
            return None if raw is None else self._finish_restore(root, files, raw)

    def _finish_restore(self, root: int, files: ProjectFiles, raw: bytes) -> WorkspaceState:
        payload = fields(_journal_payload(_RESTORE_SCHEMA, raw), {
            "snapshot_id", "backup", "staged", "parked", "old", "new", "modified",
        })
        snapshot = self._current_snapshot(root, files, payload["snapshot_id"])
        old = WorkspaceEntry.from_json(payload["old"])
        new = WorkspaceEntry.from_json(payload["new"])
        modified = Content.from_dict(payload["modified"])
        item, = _selected(snapshot, (old.input_id,))
        backup = payload["backup"]
        staged = payload["staged"]
        parked = payload["parked"]
        files.validate_write_scopes((WriteScope(files.root, (item.path, backup)),))
        if (
            not _stage_name(staged, ".mona-stage-restore-") or not _stage_name(parked, ".mona-stage-restore-")
            or staged == parked or old.path != item.path or new.path != item.path or new.input_id != old.input_id
            or new.ownership is not Ownership.MONA or new.placement is not PlacementMethod.COPY
            or old.file_identity is None or new.file_identity is None
        ):
            raise ValidationError("Invalid Workspace restoration journal")
        staged_path = str(Path(item.path).with_name(staged))
        parked_path = str(Path(item.path).with_name(parked))
        previous = _state(root)
        with _parent_directory(root, item.path) as (parent, name), _parent_directory(root, backup) as (backup_dir, copy):
            at_target = _optional_identity(parent, name)
            at_parked = _optional_identity(parent, parked)
            at_backup = _observe(root, backup, verify=True)
            placed = at_target is not None and _same_node(new.file_identity, at_target)
            if not placed:
                checked = _observe(root, staged_path, verify=True)
                if checked.measured != item.content or not _same_node(new.file_identity, checked.identity):
                    raise OperationError(Diagnostic(ErrorCode.CONTENT_MISMATCH, "The staged restoration copy has changed"))
            if at_backup.availability is Availability.MISSING and at_target == old.file_identity and at_parked is None:
                os.link(name, copy, src_dir_fd=parent, dst_dir_fd=backup_dir, follow_symlinks=False)
                os.fsync(backup_dir)
                at_backup = _observe(root, backup, verify=True)
                at_target = _optional_identity(parent, name)
            if at_backup.measured != modified or not _same_node(old.file_identity, at_backup.identity):
                raise OperationError(Diagnostic(ErrorCode.PATH_CONFLICT, "The backup does not match the modified file"))
            if at_parked is None and at_target is not None and _same_node(old.file_identity, at_target):
                at_parked = _park(parent, name, parked, at_target)
                at_target = None
            if at_parked is not None:
                checked = _observe(root, parked_path, verify=True)
                if checked.measured != modified or not _same_node(old.file_identity, checked.identity):
                    raise OperationError(Diagnostic(ErrorCode.PATH_CONFLICT, "The parked file differs from the explicit backup"))
            if at_target is None and at_parked is not None:
                try:
                    os.link(staged, name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
                except FileExistsError as exc:
                    raise OperationError(Diagnostic(ErrorCode.PATH_CONFLICT, "The restoration destination became occupied")) from exc
                os.fsync(parent)
            installed = _observe(root, item.path, verify=True)
            if installed.measured != item.content or not _same_node(new.file_identity, installed.identity):
                raise OperationError(Diagnostic(ErrorCode.PATH_CONFLICT, "The restoration destination has changed"))
            if at_parked is not None:
                os.unlink(parked, dir_fd=parent)
            staged_identity = _optional_identity(parent, staged)
            if staged_identity is not None:
                if not _same_node(new.file_identity, staged_identity):
                    raise OperationError(Diagnostic(ErrorCode.PATH_CONFLICT, "The staged restoration path was replaced"))
                os.unlink(staged, dir_fd=parent)
            os.fsync(parent)
            installed_identity = _identity(parent, name)
            if not _same_node(new.file_identity, installed_identity):
                raise OperationError(Diagnostic(ErrorCode.PATH_CONFLICT, "The restored file changed before state could be saved"))
            current = _placement_state(previous, replace(new, file_identity=installed_identity), snapshot.snapshot_id)
            _save(root, current, previous=previous)
        _clear_journal(root, RESTORE_JOURNAL, raw)
        return current

    @staticmethod
    def _verify_explicit(location: LocatedContent, expected: Content) -> bool:
        if location.status is not LookupStatus.VERIFIED_RECORD or location.content != expected:
            return False
        try:
            with _directory(location.path.parent) as root:
                return _observe(root, location.path.name, verify=True).measured == expected
        except OSError:
            return False

    def restore_existing(
        self, target: Path, placement: Placement, snapshot_id: str | None, file_identity: FileIdentity,
    ) -> None:
        """Clear explicit release after an existing file verifies, under the mutation lock."""
        with _directory(target) as root:
            _ensure_clear(root, PLACEMENT_JOURNAL, RELEASE_JOURNAL, RESTORE_JOURNAL)
            previous = _state(root)
            prior = _entries(previous).get(placement.logical_input_id)
            if prior is None or not prior.released:
                return
            current = _observe(root, placement.path, verify=True)
            if (
                placement.content is None or current.measured != placement.content
                or current.identity != file_identity
            ):
                raise OperationError(Diagnostic(ErrorCode.PATH_CONFLICT, "The existing file changed before restoration"))
            entry = WorkspaceEntry(
                placement.logical_input_id, placement.path, Availability.AVAILABLE, Verification.VERIFIED,
                placement=PlacementMethod.EXISTING, file_identity=file_identity,
            )
            _save(root, _placement_state(previous, entry, snapshot_id), previous=previous)

    def prepare_placement(
        self, target: Path, placement: Placement, snapshot_id: str | None, staged_identity: FileIdentity,
    ) -> None:
        """Record the staged node under the enclosing Workspace mutation lock."""
        if placement.method not in _OWNED_METHODS or placement.content is None:
            raise ValidationError("A managed placement requires a method and fixed Content")
        entry = WorkspaceEntry(
            placement.logical_input_id, placement.path, Availability.AVAILABLE, Verification.VERIFIED,
            Ownership.MONA, placement.method, file_identity=staged_identity,
        )
        WorkspaceState(snapshot_id, (entry,))
        with _directory(target) as root:
            _ensure_clear(root, RELEASE_JOURNAL, PLACEMENT_JOURNAL)
            if _observe(root, placement.path).availability is not Availability.MISSING:
                raise OperationError(Diagnostic(ErrorCode.PATH_CONFLICT, "The destination appeared before placement"))
            raw = _journal_bytes(_PLACEMENT_SCHEMA, {
                "snapshot_id": snapshot_id, "entry": entry.to_json(), "content": placement.content.to_dict(),
            })
            _write_journal(root, PLACEMENT_JOURNAL, raw)

    def record_placement(
        self, target: Path, placement: Placement, snapshot_id: str | None, file_identity: FileIdentity,
    ) -> None:
        with _directory(target) as root:
            raw = _read_journal(root, PLACEMENT_JOURNAL)
            if raw is None:
                raise ValidationError("Managed placement requires a staged journal")
            entry, saved_id, content = self._placement_payload(raw)
            if (entry.input_id, entry.path, entry.placement, saved_id, content) != (
                placement.logical_input_id, placement.path, placement.method, snapshot_id, placement.content,
            ):
                raise ValidationError("Placement does not match the staged journal")
            if not _same_node(entry.file_identity, file_identity):
                raise ValidationError("Installed file does not match the staged node")
            with _parent_directory(root, entry.path) as (parent, name):
                if _identity(parent, name) != file_identity:
                    raise OperationError(Diagnostic(ErrorCode.PATH_CONFLICT, "The installed file changed before recording"))
            previous = _state(root)
            current = replace(entry, file_identity=file_identity)
            _save(root, _placement_state(previous, current, snapshot_id), previous=previous)
            _clear_journal(root, PLACEMENT_JOURNAL, raw)

    @staticmethod
    def _placement_payload(raw: bytes) -> tuple[WorkspaceEntry, str | None, Content]:
        payload = fields(_journal_payload(_PLACEMENT_SCHEMA, raw), {"entry", "snapshot_id", "content"})
        entry = WorkspaceEntry.from_json(payload["entry"])
        WorkspaceState(payload["snapshot_id"], (entry,))
        if entry.placement not in _OWNED_METHODS or entry.ownership is not Ownership.MONA or entry.file_identity is None:
            raise ValidationError("Invalid managed placement journal entry")
        return entry, payload["snapshot_id"], Content.from_dict(payload["content"])

    def recover_placements(self, target: Path) -> bool:
        """Recover verified publications under the target lock."""
        try:
            with project_lock(target), _directory(target) as root:
                _ensure_clear(root, RELEASE_JOURNAL, RESTORE_JOURNAL)
                raw = _read_journal(root, PLACEMENT_JOURNAL)
                if raw is None:
                    return False
                header = loads(raw.partition(b"\n")[0])
                if isinstance(header, dict) and header.get("schema") == _PLACEMENT_BATCH_SCHEMA:
                    _recover_placement_batch(root, raw)
                    return True
                entry, snapshot_id, content = self._placement_payload(raw)
                current = _observe(root, entry.path)
                if current.identity is not None and _same_node(entry.file_identity, current.identity):
                    known_link = current.identity if entry.placement is PlacementMethod.SYMLINK else None
                    measured = _observe(root, entry.path, verify=True, trusted_link=known_link)
                    if measured.measured == content and measured.identity == current.identity:
                        previous = _state(root)
                        known = _entries(previous).get(entry.input_id)
                        if entry.placement is PlacementMethod.HARDLINK and (
                            known is None or known.file_identity != current.identity or known.ownership is not Ownership.MONA
                        ):
                            entry = replace(entry, ownership=Ownership.UNKNOWN)
                        final = replace(entry, file_identity=current.identity)
                        _save(root, _placement_state(previous, final, snapshot_id), previous=previous)
                _clear_journal(root, PLACEMENT_JOURNAL, raw)
                return True
        except FileNotFoundError:
            if target.exists():
                raise
            return False

    def _hold_recovery(self, items: tuple[LogicalInput, ...]):
        hold = getattr(self.storage, "hold_recovery", None)
        contents = tuple(dict.fromkeys(item.content for item in items))
        return hold(contents) if hold is not None and contents else nullcontext(False)

    def _other_copies(
        self, root: int, files: ProjectFiles, snapshot: Snapshot, selected: tuple[LogicalInput, ...],
        ignored: set[Path], saved: dict[str, WorkspaceEntry], *, cache_guarded: bool | None,
        guards: CopyLocks | None = None,
    ) -> set[str]:
        wanted = {item.content.id for item in selected}
        known = set()
        for item in snapshot.inputs:
            key = item.content.id
            path = files.root / item.path
            if key not in wanted or key in known or path in ignored:
                continue
            try:
                if path.resolve(strict=True) in ignored:
                    continue
            except (OSError, RuntimeError):
                continue
            seen = _observe(root, item.path, verify=True, trusted_link=_known_link(saved.get(item.id)))
            if seen.measured == item.content and _protect_copy(path, seen.identity, guards):
                known.add(key)
        known.update(self._local_recovery_copies(root, files, snapshot, wanted - known, ignored, guards))
        pins = {item.content.id: item.content for item in selected if item.content.id not in known}
        policy = ExecutionPolicy(offline=True)
        queries = tuple(StoreQuery(key, content) for key, content in sorted(pins.items()))
        for key, locations in self._lookup(queries, policy, release=True).items():
            if key not in pins:
                continue
            for location in locations:
                try:
                    path = location.path.resolve(strict=True)
                except (OSError, RuntimeError):
                    continue
                if (
                    location.tier is StorageTier.STAGING or not is_durable_recovery_path(path)
                    or (cache_guarded is False and location.tier is StorageTier.PRIVATE_CACHE)
                    or location.path in ignored or path in ignored
                ):
                    continue
                try:
                    identity = scoped_identity(location.path.parent, location.path.name)
                    if self._verified(location, pins[key]) and _protect_copy(location.path, identity, guards):
                        known.add(key)
                        break
                except OSError:
                    continue
        if self.publicly_recoverable is not None:
            for item in selected:
                if item.content.id not in known and self.publicly_recoverable(item):
                    known.add(item.content.id)
        return known

    @staticmethod
    def _local_recovery_copies(
        root: int, files: ProjectFiles, snapshot: Snapshot, needed: set[str], ignored: set[Path],
        guards: CopyLocks | None,
    ) -> set[str]:
        if not needed:
            return set()
        try:
            raw = _read_metadata(root, files.intent)
            intent = loads_intent(raw) if raw is not None else None
        except (OSError, ValidationError):
            return set()
        if intent is None:
            return set()
        requests = {request.key: request for request in intent.requests if request.provider == "local"}
        pins = {item.id: item.content for item in snapshot.inputs if item.content.id in needed
                and any(source.provider == "local" for source in item.sources)}
        known = set()
        for record in snapshot.requests:
            request = requests.get(record.key)
            if request is None or request.fingerprint != record.fingerprint or files.root / request.path in ignored:
                continue
            members = [pins[item_id] for item_id in record.members if item_id in pins and pins[item_id].id not in known]
            if members:
                seen = _observe(root, request.path, verify=True)
                if seen.measured in members and _protect_copy(files.root / request.path, seen.identity, guards):
                    known.add(seen.measured.id)
        return known

    def _release_plan(
        self, root: int, files: ProjectFiles, snapshot: Snapshot, selected: tuple[LogicalInput, ...],
        previous: WorkspaceState | None, *, cache_guarded: bool | None = None,
    ) -> ReleasePlan:
        files.validate_write_scopes((WriteScope(files.root, tuple(item.path for item in selected)),))
        saved = _entries(previous)
        ignored = {files.root / item.path for item in selected}
        ignored |= {path.parent.resolve() / path.name for path in ignored}
        releasable = set()
        diagnostics = []
        for item in selected:
            entry = saved.get(item.id)
            seen, _ = _entry(root, item, entry, verify=True)
            if entry is not None and entry.released and seen.availability is Availability.MISSING:
                releasable.add(item.id)
            elif seen.ownership is not Ownership.MONA or seen.placement not in _OWNED_METHODS:
                diagnostics.append(Diagnostic(
                    ErrorCode.OWNERSHIP_UNKNOWN, "Workspace ownership does not authorize removal",
                    logical_input_id=item.id,
                ))
            elif seen.verification is not Verification.VERIFIED:
                diagnostics.append(Diagnostic(
                    ErrorCode.CONTENT_MISMATCH, "The managed placement could not be verified",
                    logical_input_id=item.id,
                ))
            else:
                releasable.add(item.id)
        active = tuple(item for item in selected if item.id in releasable and not saved[item.id].released)
        recoverable = self._other_copies(root, files, snapshot, active, ignored, saved, cache_guarded=cache_guarded)
        for item in active:
            if item.content.id not in recoverable:
                releasable.remove(item.id)
                diagnostics.append(Diagnostic(
                    ErrorCode.LAST_KNOWN_COPY, "No independent verified copy is available",
                    logical_input_id=item.id,
                ))
        return ReleasePlan(files, snapshot.snapshot_id, tuple(item.id for item in selected), tuple(sorted(releasable)), tuple(diagnostics))

    def plan_release(self, files: ProjectFiles, snapshot: Snapshot, logical_input_ids: tuple[str, ...]) -> ReleasePlan:
        selected = _selected(snapshot, logical_input_ids)
        with project_lock(files.root, write=False), _directory(files.root) as root:
            _ensure_clear(root, PROJECT_JOURNAL, PLACEMENT_JOURNAL, RELEASE_JOURNAL, RESTORE_JOURNAL)
            return self._release_plan(root, files, snapshot, selected, _state(root))

    @staticmethod
    def _current_snapshot(root: int, files: ProjectFiles, expected: str) -> Snapshot:
        raw = _read_metadata(root, files.snapshot)
        if raw is None:
            raise OperationError(Diagnostic(ErrorCode.PROJECT_CHANGED, "The current Snapshot is missing"))
        return loads_snapshot(raw, expected_id=expected)

    def release(self, plan: ReleasePlan) -> WorkspaceState:
        files = plan.files
        with self.mutation(files.root, project=files), _directory(files.root) as root:
            snapshot = self._current_snapshot(root, files, plan.snapshot_id)
            selected = _selected(snapshot, plan.logical_input_ids)
            with self._hold_recovery(selected) as cache_guarded, ExitStack() as stack:
                previous = _state(root)
                fresh = self._release_plan(root, files, snapshot, selected, previous, cache_guarded=cache_guarded)
                if set(fresh.releasable) != set(fresh.logical_input_ids) or set(fresh.releasable) != set(plan.releasable):
                    raise OperationError(fresh.diagnostics[0] if fresh.diagnostics else Diagnostic(
                        ErrorCode.PROJECT_CHANGED, "The release plan no longer matches the Workspace",
                    ))
                saved = _entries(previous)
                rows = tuple(
                    _ReleaseItem(saved[item.id], item.content, ".mona-stage-release-" + secrets.token_hex(16))
                    for item in selected if not saved[item.id].released
                )
                if not rows:
                    return previous or WorkspaceState(snapshot.snapshot_id)
                raw = _journal_bytes(_RELEASE_SCHEMA, {
                    "snapshot_id": snapshot.snapshot_id,
                    "state": previous.to_json(),
                    "rows": [
                        {"entry": row.entry.to_json(), "content": row.content.to_dict(), "parked": row.parked}
                        for row in rows
                    ],
                })
                guards = CopyLocks(stack)
                for row in rows:
                    self._protect_release_target(root, files, row, guards, allow_missing=False)
                _write_journal(root, RELEASE_JOURNAL, raw)
                result = self._finish_release(root, files, raw, cache_guarded=cache_guarded, guards=guards)
                by_id = _entries(result)
                if not all(by_id[item.id].released for item in selected):
                    raise OperationError(Diagnostic(ErrorCode.LAST_KNOWN_COPY, "The release was rolled back to preserve the remaining copy"))
                return result

    def recover_release(self, files: ProjectFiles) -> WorkspaceState | None:
        with project_lock(files.root), _directory(files.root) as root:
            _ensure_clear(root, PROJECT_JOURNAL, PLACEMENT_JOURNAL, RESTORE_JOURNAL)
            raw = _read_journal(root, RELEASE_JOURNAL)
            if raw is None:
                return None
            payload = _journal_payload(_RELEASE_SCHEMA, raw)
            snapshot = self._current_snapshot(root, files, payload["snapshot_id"])
            ids = tuple(WorkspaceEntry.from_json(row["entry"]).input_id for row in payload["rows"])
            with self._hold_recovery(_selected(snapshot, ids)) as cache_guarded, ExitStack() as stack:
                return self._finish_release(root, files, raw, cache_guarded=cache_guarded, guards=CopyLocks(stack))

    @staticmethod
    def _protect_release_target(
        root: int, files: ProjectFiles, row: _ReleaseItem, guards: CopyLocks, *, allow_missing: bool,
    ) -> None:
        entry = row.entry
        if entry.placement is PlacementMethod.SYMLINK:
            return
        with _parent_directory(root, entry.path) as (parent, name):
            for basename in (name, row.parked):
                identity = _optional_identity(parent, basename)
                if identity is not None and _same_node(entry.file_identity, identity):
                    path = (files.root / entry.path).with_name(basename)
                    if guards.acquire(path, shared=False, expected=identity):
                        return
                    raise OperationError(Diagnostic(
                        ErrorCode.LAST_KNOWN_COPY, "The placement is in use as a recovery copy",
                        logical_input_id=entry.input_id,
                    ))
            if allow_missing and all(_optional_identity(parent, basename) is None for basename in (name, row.parked)):
                return
        raise OperationError(Diagnostic(
            ErrorCode.PATH_CONFLICT, "The placement or parked copy changed before release",
            logical_input_id=entry.input_id,
        ))

    def _finish_release(
        self, root: int, files: ProjectFiles, raw: bytes, *, cache_guarded: bool, guards: CopyLocks,
    ) -> WorkspaceState:
        payload = fields(_journal_payload(_RELEASE_SCHEMA, raw), {"snapshot_id", "state", "rows"})
        snapshot = self._current_snapshot(root, files, payload["snapshot_id"])
        previous = WorkspaceState.from_json(payload["state"])
        current = _state(root)
        if not isinstance(payload["rows"], list) or not payload["rows"]:
            raise ValidationError("Invalid Workspace release journal")
        saved = _entries(previous)
        rows = []
        for value in payload["rows"]:
            row = fields(value, {"entry", "content", "parked"})
            entry = WorkspaceEntry.from_json(row["entry"])
            parked = row["parked"]
            if (
                not _stage_name(parked, ".mona-stage-release-")
                or entry != saved.get(entry.input_id) or entry.file_identity is None
                or entry.ownership is not Ownership.MONA or entry.placement not in _OWNED_METHODS
            ):
                raise ValidationError("Invalid Workspace release entry")
            rows.append(_ReleaseItem(entry, Content.from_dict(row["content"]), parked))
        selected = _selected(snapshot, tuple(row.entry.input_id for row in rows))
        files.validate_write_scopes((WriteScope(files.root, tuple(item.path for item in selected)),))
        by_id = {item.id: item for item in selected}
        final_entries = dict(saved)
        for row in rows:
            item = by_id[row.entry.input_id]
            if (row.entry.path, row.content) != (item.path, item.content):
                raise ValidationError("Release journal does not match the pinned Content")
            final_entries[item.id] = WorkspaceEntry(
                item.id, item.path, Availability.MISSING, Verification.NOT_CHECKED, released=True,
            )
        final = WorkspaceState(snapshot.snapshot_id, tuple(final_entries.values()))
        if current not in (previous, final):
            raise OperationError(Diagnostic(ErrorCode.PROJECT_CHANGED, "Workspace metadata differs from the release journal"))
        ignored = {files.root / row.entry.path for row in rows}
        ignored.update((files.root / row.entry.path).with_name(row.parked) for row in rows)
        ignored |= {path.parent.resolve() / path.name for path in ignored}
        for row in rows:
            self._protect_release_target(root, files, row, guards, allow_missing=current == final)
        active = self._other_copies(
            root, files, snapshot, selected, ignored, saved, cache_guarded=cache_guarded, guards=guards,
        )
        if active != {item.content.id for item in selected}:
            if current == previous:
                self._rollback_release(root, rows)
                _clear_journal(root, RELEASE_JOURNAL, raw)
                return previous
            raise OperationError(Diagnostic(ErrorCode.LAST_KNOWN_COPY, "The release recovery requires an independent verified copy"))

        parked_nodes = set()
        for row in rows:
            entry = row.entry
            with _parent_directory(root, entry.path) as (parent, name):
                parked_id = _optional_identity(parent, row.parked)
                source_id = _optional_identity(parent, name)
                if parked_id is None and source_id is None and current == final:
                    continue
                approved = entry.file_identity
                inode = (approved.device, approved.inode)
                source_matches = source_id is not None and (
                    source_id == approved or (inode in parked_nodes and _same_node(approved, source_id))
                )
                if parked_id is None and current == previous and source_matches:
                    parked_id = _park(parent, name, row.parked, source_id)
                    source_id = None
                if parked_id is None or source_id is not None or not _same_node(approved, parked_id):
                    raise OperationError(Diagnostic(
                        ErrorCode.PATH_CONFLICT, "A destination or parked copy differs from the release journal",
                        logical_input_id=entry.input_id,
                    ))
                parked_nodes.add(inode)
                parked_path = str(Path(entry.path).with_name(row.parked))
                expected_link = parked_id if entry.placement is PlacementMethod.SYMLINK else None
                checked = _observe(root, parked_path, verify=True, trusted_link=expected_link)
                if checked.measured != row.content or checked.identity != parked_id:
                    raise OperationError(Diagnostic(
                        ErrorCode.CONTENT_MISMATCH, "The parked copy no longer matches the fixed Content",
                        logical_input_id=entry.input_id,
                    ))
        _save(root, final, previous=current)
        for row in rows:
            with _parent_directory(root, row.entry.path) as (parent, name):
                try:
                    parked_id = _identity(parent, row.parked)
                except FileNotFoundError:
                    continue
                if not _same_node(row.entry.file_identity, parked_id):
                    raise OperationError(Diagnostic(ErrorCode.PATH_CONFLICT, "A parked copy changed before cleanup"))
                os.unlink(row.parked, dir_fd=parent)
                os.fsync(parent)
        _clear_journal(root, RELEASE_JOURNAL, raw)
        return final

    @staticmethod
    def _rollback_release(root: int, rows: list[_ReleaseItem]) -> None:
        for row in rows:
            entry = row.entry
            with _parent_directory(root, entry.path) as (parent, name):
                at_target = _optional_identity(parent, name)
                at_parked = _optional_identity(parent, row.parked)
                if at_target is not None and at_parked is None and _same_node(entry.file_identity, at_target):
                    continue
                if at_target is not None or at_parked is None or not _same_node(entry.file_identity, at_parked):
                    raise OperationError(Diagnostic(
                        ErrorCode.PATH_CONFLICT, "The release cannot restore a parked copy without a collision",
                        logical_input_id=entry.input_id,
                    ))
                _park(parent, row.parked, name, at_parked)
