"""Recoverable, conditional writes of the project definition files."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from hashlib import sha256

from mona.contracts.common import ProjectFiles, ProjectRevision, WriteScope
from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError
from mona.contracts.storage import ProjectMutation, RecoveryReport
from mona.core.canonical import (
    ValidationError,
    _atomic_write_at,
    canonicalize,
    digest,
    fields,
    loads,
)
from mona.core.file_lock import project_lock
from mona.core.intent import dumps_intent, loads_intent
from mona.core.pending import (
    dumps_pending,
    loads_pending,
    validate_pending_context,
    validate_pending_promotion,
)
from mona.core.snapshot import dumps_snapshot, loads_snapshot
from mona.core.state import STATE_DIRECTORY, _directory, _read_metadata

PROJECT_JOURNAL = "pending-transition.json"
PLACEMENT_JOURNAL = "placement-transition.json"
RELEASE_JOURNAL = "release-transition.json"
RESTORE_JOURNAL = "restore-transition.json"
_SCHEMA = "mona.project-transition/1"
_LABELS = ("intent", "snapshot", "pending")


def _error(code: ErrorCode, message: str) -> OperationError:
    return OperationError(Diagnostic(code, message))


@contextmanager
def _journal_directory(root: int, *, create: bool = False) -> Iterator[int | None]:
    if create:
        try:
            os.mkdir(STATE_DIRECTORY, mode=0o700, dir_fd=root)
        except FileExistsError:
            pass
        else:
            os.fsync(root)
    with ExitStack() as stack:
        try:
            directory = stack.enter_context(_directory(STATE_DIRECTORY, parent=root))
        except FileNotFoundError:
            directory = None
        yield directory


def _read_journal(root: int, name: str) -> bytes | None:
    with _journal_directory(root) as directory:
        return None if directory is None else _read_metadata(directory, name)


def _write_journal(root: int, name: str, payload: bytes) -> None:
    with _journal_directory(root, create=True) as directory:
        if directory is None:
            raise _error(ErrorCode.TRANSACTION_CONFLICT, "The journal directory disappeared")
        _atomic_write_at(directory, name, payload, overwrite=False)


def _clear_journal(root: int, name: str, expected: bytes) -> None:
    with _journal_directory(root) as directory:
        if directory is None or _read_metadata(directory, name) != expected:
            raise _error(ErrorCode.TRANSACTION_CONFLICT, "The transaction journal changed")
        os.unlink(name, dir_fd=directory)
        os.fsync(directory)


def _journal_bytes(schema: str, payload: dict) -> bytes:
    return canonicalize({"schema": schema, "payload": payload, "digest": digest(schema, payload)}) + b"\n"


def _journal_payload(schema: str, raw: bytes) -> dict:
    row = fields(loads(raw), {"schema", "payload", "digest"})
    payload = row["payload"]
    if row["schema"] != schema or not isinstance(payload, dict) or row["digest"] != digest(schema, payload):
        raise _error(ErrorCode.TRANSACTION_CONFLICT, "The transaction journal is invalid")
    return payload


def _revision(data: tuple[bytes | None, ...]) -> ProjectRevision:
    return ProjectRevision(*(None if raw is None else sha256(raw).hexdigest() for raw in data))


def _capture(root: int, files: ProjectFiles) -> tuple[bytes | None, ...]:
    return tuple(_read_metadata(root, getattr(files, label)) for label in _LABELS)


def _validate(files: ProjectFiles, data: tuple[bytes | None, ...]) -> None:
    intent_raw, snapshot_raw, pending_raw = data
    snapshot = loads_snapshot(snapshot_raw) if snapshot_raw is not None else None
    pending = loads_pending(pending_raw) if pending_raw is not None else None
    if intent_raw is not None:
        validate_pending_context(pending, loads_intent(intent_raw), snapshot)
    elif pending is not None:
        raise ValidationError("Pending resolution requires an Intent")
    for definition in (snapshot, pending):
        if definition is not None:
            files.validate_write_scopes((WriteScope(files.root, tuple(item.path for item in definition.inputs)),))


def _ensure_clear(root: int, *names: str) -> None:
    with _journal_directory(root) as directory:
        if directory is None:
            return
        for name in names:
            try:
                os.stat(name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                continue
            raise _error(ErrorCode.RECOVERY_REQUIRED, "An interrupted project operation requires recovery")


def _apply(
    root: int, files: ProjectFiles, payload: dict, journal: bytes, current: tuple[bytes | None, ...],
) -> ProjectRevision:
    row = fields(payload, {"files", "before", "changes"})
    names = tuple(getattr(files, label) for label in _LABELS)
    if row["files"] != list(names):
        raise _error(ErrorCode.TRANSACTION_CONFLICT, "Project names do not match the journal")
    before = row["before"]
    changes = row["changes"]
    if not isinstance(before, list) or len(before) != len(names) or not isinstance(changes, list):
        raise ValidationError("Invalid project journal entries")
    ProjectRevision(*before)
    expected = list(before)
    written: list[tuple[int, bytes | None]] = []
    resume = 0 if _revision(current) == ProjectRevision(*expected) else None
    for change in changes:
        if not isinstance(change, list) or len(change) != 2 or change[0] not in _LABELS:
            raise ValidationError("Invalid project journal change")
        label, value = change
        index = _LABELS.index(label)
        if index in {previous for previous, _ in written} or (value is None and label != "pending"):
            raise ValidationError("Invalid project journal replacement")
        if value is not None and not isinstance(value, str):
            raise ValidationError("Invalid project journal document")
        try:
            data = bytes.fromhex(value) if value is not None else None
        except ValueError as exc:
            raise ValidationError("Invalid project journal document encoding") from exc
        expected[index] = sha256(data).hexdigest() if data is not None else None
        written.append((index, data))
        if _revision(current) == ProjectRevision(*expected):
            resume = len(written)
    if resume is None:
        raise _error(ErrorCode.PROJECT_CHANGED, "Project files differ from the transaction journal")
    final = list(current)
    for index, data in written:
        final[index] = data
    _validate(files, tuple(final))
    if final[2] is None and any(index == 1 for index, _ in written):
        _validate_promotion(current, final[0], final[1])
    observed = list(current)
    for index, data in written[resume:]:
        if _capture(root, files) != tuple(observed) or _read_journal(root, PROJECT_JOURNAL) != journal:
            raise _error(ErrorCode.PROJECT_CHANGED, "Project files changed during the transaction")
        name = names[index]
        if data is None:
            os.unlink(name, dir_fd=root)
            os.fsync(root)
        else:
            _atomic_write_at(root, name, data, overwrite=observed[index] is not None)
        observed[index] = data
    if _capture(root, files) != tuple(final):
        raise _error(ErrorCode.PROJECT_CHANGED, "Project files changed during the transaction")
    _clear_journal(root, PROJECT_JOURNAL, journal)
    return _revision(tuple(final))


def _validate_promotion(
    starting: tuple[bytes | None, ...], intent: bytes | None, replacement: bytes | None,
) -> None:
    _, snapshot, pending = starting
    if pending is not None:
        if intent is None or replacement is None:
            raise ValidationError("Pending promotion requires both an Intent and a Snapshot")
        validate_pending_promotion(
            loads_pending(pending), loads_snapshot(replacement), loads_intent(intent),
            loads_snapshot(snapshot) if snapshot is not None else None,
        )


class _Session:
    def __init__(self, root: int, files: ProjectFiles, initial: tuple[bytes | None, ...]) -> None:
        self._root = root
        self._files = files
        self._initial = initial
        self._changes: tuple[tuple[str, bytes | None], ...] | None = None
        self._active = True
        self._committed = False

    @property
    def revision(self) -> ProjectRevision:
        return _revision(self._initial)

    def stage(self, mutation: ProjectMutation) -> None:
        if not self._active or self._committed:
            raise ValidationError("Project write session is closed")
        candidates = (
            ("pending", dumps_pending(mutation.pending) if mutation.pending is not None else None),
            ("snapshot", dumps_snapshot(mutation.snapshot) if mutation.snapshot is not None else None),
            ("intent", dumps_intent(mutation.intent).encode("utf-8") if mutation.intent is not None else None),
        )
        changes = [(label, data) for label, data in candidates if data is not None]
        if mutation.clear_pending:
            changes.append(("pending", None))
        final = dict(zip(_LABELS, self._initial, strict=True))
        final.update(changes)
        _validate(self._files, tuple(final.values()))
        if mutation.clear_pending and mutation.snapshot is not None:
            _validate_promotion(self._initial, final["intent"], final["snapshot"])
        self._changes = tuple((label, data) for label, data in changes if self._initial[_LABELS.index(label)] != data)

    def commit(self) -> ProjectRevision:
        if not self._active or self._committed or self._changes is None:
            raise ValidationError("Project write session has no staged mutation")
        if _capture(self._root, self._files) != self._initial:
            raise _error(ErrorCode.PROJECT_CHANGED, "Project files changed before commit")
        _ensure_clear(self._root, PROJECT_JOURNAL, PLACEMENT_JOURNAL, RELEASE_JOURNAL, RESTORE_JOURNAL)
        self._committed = True
        if not self._changes:
            return self.revision
        revision = self.revision
        payload = {
            "files": [getattr(self._files, label) for label in _LABELS],
            "before": [revision.intent_sha256, revision.snapshot_sha256, revision.pending_sha256],
            "changes": [[label, data.hex() if data is not None else None] for label, data in self._changes],
        }
        raw = _journal_bytes(_SCHEMA, payload)
        _write_journal(self._root, PROJECT_JOURNAL, raw)
        return _apply(self._root, self._files, payload, raw, self._initial)


class ProjectJournal:
    """Persist and recover project metadata changes under the project lock."""

    def revision(self, files: ProjectFiles) -> ProjectRevision:
        with project_lock(files.root, write=False), _directory(files.root) as root:
            _ensure_clear(root, PROJECT_JOURNAL)
            captured = _capture(root, files)
            _validate(files, captured)
            return _revision(captured)

    @contextmanager
    def begin(
        self, files: ProjectFiles, *, expected: ProjectRevision, write_scopes: tuple[WriteScope, ...] = (),
    ) -> Iterator[_Session]:
        files.validate_write_scopes(write_scopes)
        with project_lock(files.root), _directory(files.root) as root:
            _ensure_clear(root, PROJECT_JOURNAL, PLACEMENT_JOURNAL, RELEASE_JOURNAL, RESTORE_JOURNAL)
            initial = _capture(root, files)
            if _revision(initial) != expected:
                raise _error(ErrorCode.PROJECT_CHANGED, "Project files changed since the expected revision")
            _validate(files, initial)
            session = _Session(root, files, initial)
            try:
                yield session
            finally:
                session._active = False

    def recover(self, files: ProjectFiles) -> RecoveryReport:
        with project_lock(files.root), _directory(files.root) as root:
            captured = _capture(root, files)
            current = _read_journal(root, PROJECT_JOURNAL)
            if current is not None:
                payload = _journal_payload(_SCHEMA, current)
                return RecoveryReport(_apply(root, files, payload, current, captured), True)
            _validate(files, captured)
            return RecoveryReport(_revision(captured), False)
