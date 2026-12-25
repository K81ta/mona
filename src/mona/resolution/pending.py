"""Coordinate adopted input membership, pinning, and Snapshot promotion."""

from __future__ import annotations

import os
import stat
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

from mona.contracts.common import (
    InputScope,
    ProjectFiles,
    ProjectRevision,
    WritePurpose,
    WriteScope,
)
from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError
from mona.contracts.resolution import ContentPin, ProjectView
from mona.contracts.storage import ProjectMutation, ProjectTransaction
from mona.core.canonical import ValidationError
from mona.core.intent import loads_intent
from mona.core.pending import PendingResolution, loads_pending, validate_pending_context
from mona.core.snapshot import Snapshot, loads_snapshot
from mona.core.state import WorkspaceState

from .scope import select_input_ids


def _error(code: ErrorCode, message: str) -> OperationError:
    return OperationError(Diagnostic(code, message))


def validate_pending(project: ProjectView) -> PendingResolution | None:
    """Validate all shared checkpoint relationships without consulting Upstream or stores."""
    intent, pending = project.intent, project.pending
    if pending is None and project.revision.pending_sha256 is not None:
        raise _error(ErrorCode.PENDING_CONFLICT, "The observed Pending file is missing from the project view")
    if project.snapshot is None and project.revision.snapshot_sha256 is not None:
        raise _error(ErrorCode.INVALID_SNAPSHOT, "The observed Snapshot file is missing from the project view")
    if intent is None:
        if pending is not None:
            raise _error(ErrorCode.PENDING_CONFLICT, "Pending has no corresponding Intent")
        if project.revision.intent_sha256 is not None:
            raise _error(ErrorCode.INVALID_INTENT, "The observed Intent file is missing from the project view")
        return None
    if pending is None and intent.pending_id is not None:
        raise _error(ErrorCode.PENDING_MISSING, "Intent refers to a missing Pending record")
    try:
        validate_pending_context(pending, intent, project.snapshot)
        if pending is not None:
            paths = WriteScope(project.files.root, tuple(item.path for item in pending.inputs))
            project.files.validate_write_scopes((paths,))
    except ValidationError as exc:
        raise _error(
            ErrorCode.PENDING_CONFLICT,
            "Pending does not agree with Intent, the base Snapshot, or project paths",
        ) from exc
    return pending


def _read_document(root: Path, name: str) -> bytes | None:
    parent = None
    try:
        if os.name == "posix":
            parent = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        path = name if parent is not None else root / name
        try:
            if not stat.S_ISREG(os.stat(path, dir_fd=parent, follow_symlinks=False).st_mode):
                raise _error(ErrorCode.INVALID_PATH, "Project metadata must be a regular file")
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            descriptor = os.open(path, flags, dir_fd=parent)
        except FileNotFoundError:
            return None
        with os.fdopen(descriptor, "rb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                raise _error(ErrorCode.INVALID_PATH, "Project metadata must be a regular file")
            return file.read()
    except PermissionError as exc:
        raise _error(ErrorCode.PERMISSION_DENIED, "Cannot read project metadata") from exc
    except OSError as exc:
        raise _error(ErrorCode.IO_ERROR, "Cannot read project metadata") from exc
    finally:
        if parent is not None:
            os.close(parent)


def load_project(
    files: ProjectFiles,
    transactions: ProjectTransaction,
    *,
    workspace: WorkspaceState | None = None,
) -> ProjectView:
    """Read portable definitions and bind the parsed view to the observed byte revision."""
    documents = [_read_document(files.root, name) for name in (files.intent, files.snapshot, files.pending)]
    revision = ProjectRevision(*(sha256(data).hexdigest() if data is not None else None for data in documents))
    try:
        latest = transactions.revision(files)
    except ValidationError:
        # Parse each document below to report the specific broken relationship.
        latest = None
    parsed = []
    for data, load, code, message in zip(
        documents,
        (loads_intent, loads_snapshot, loads_pending),
        (ErrorCode.INVALID_INTENT, ErrorCode.INVALID_SNAPSHOT, ErrorCode.PENDING_CONFLICT),
        ("Project Intent is invalid", "Project Snapshot is invalid", "Project Pending record is invalid"),
        strict=True,
    ):
        try:
            parsed.append(load(data) if data is not None else None)
        except ValidationError as exc:
            raise _error(code, message) from exc
    project = ProjectView(files, revision, *parsed, workspace=workspace)
    validate_pending(project)
    if latest is None:
        raise _error(ErrorCode.INVALID_SNAPSHOT, "Project definition conflicts with the local filesystem layout")
    if latest != revision:
        raise _error(ErrorCode.PROJECT_CHANGED, "Project changed while its metadata was being read")
    return project


class PendingController:
    """Commit only metadata through a ProjectTransaction, independently of placement."""

    def __init__(self, transactions: ProjectTransaction) -> None:
        self.transactions = transactions

    def validate(self, project: ProjectView) -> PendingResolution | None:
        return validate_pending(project)

    def _required(self, project: ProjectView) -> PendingResolution:
        pending = self.validate(project)
        if pending is None:
            raise _error(ErrorCode.PENDING_MISSING, "The operation requires an adopted Pending record")
        return pending

    def _commit(
        self,
        project: ProjectView,
        mutation: ProjectMutation,
        write_scopes: tuple[WriteScope, ...] | None,
    ) -> ProjectView:
        names = (
            (project.files.intent, mutation.intent is not None),
            (project.files.snapshot, mutation.snapshot is not None),
            (project.files.pending, mutation.pending is not None or mutation.clear_pending),
        )
        paths = tuple(name for name, written in names if written)
        if write_scopes is None:
            write_scopes = (WriteScope(project.files.root, paths, purpose=WritePurpose.PROJECT_METADATA),)
        if any(
            not any(
                scope.purpose is WritePurpose.PROJECT_METADATA and scope.permits(project.files.root / name)
                for scope in write_scopes
            )
            for name in paths
        ):
            raise _error(ErrorCode.APPROVAL_MISMATCH, "Pending metadata writes exceed the authorized scope")
        project.files.validate_write_scopes(write_scopes)
        with self.transactions.begin(project.files, expected=project.revision, write_scopes=write_scopes) as session:
            session.stage(mutation)
            revision = session.commit()
        return replace(
            project,
            revision=revision,
            intent=mutation.intent if mutation.intent is not None else project.intent,
            snapshot=mutation.snapshot if mutation.snapshot is not None else project.snapshot,
            pending=None if mutation.clear_pending else mutation.pending or project.pending,
        )

    def adopt(
        self,
        project: ProjectView,
        pending: PendingResolution,
        *,
        write_scopes: tuple[WriteScope, ...] | None = None,
    ) -> ProjectView:
        """Adopt the complete intended membership before any subset is acquired."""
        if self.validate(project) is not None:
            raise _error(ErrorCode.PENDING_CONFLICT, "A Pending record has already been adopted")
        if project.intent is None:
            raise _error(ErrorCode.INVALID_INTENT, "Adopting input membership requires Intent")
        intent = project.intent.with_pending(pending.pending_id, pending.record_id)
        candidate = replace(project, intent=intent, pending=pending)
        self.validate(candidate)
        if not pending.unpinned:
            return self._commit(project, ProjectMutation(snapshot=pending.promote()), write_scopes)
        return self._commit(project, ProjectMutation(intent=intent, pending=pending), write_scopes)

    def pin(
        self,
        project: ProjectView,
        pins: tuple[ContentPin, ...],
        *,
        write_scopes: tuple[WriteScope, ...] | None = None,
    ) -> ProjectView:
        """Attach verified Content to adopted inputs and atomically promote the final pins."""
        pending = self._required(project)
        by_id = {pin.logical_input_id: pin.content for pin in pins}
        if len(by_id) != len(pins):
            raise _error(ErrorCode.INVALID_ARGUMENT, "Duplicate logical input in pin results")
        try:
            updated = pending.pin(by_id)
        except ValidationError as exc:
            raise _error(ErrorCode.PENDING_CONFLICT, "Content pins conflict with the adopted inputs") from exc
        if updated == pending and pending.unpinned:
            if self.transactions.revision(project.files) != project.revision:
                raise _error(ErrorCode.PROJECT_CHANGED, "Project changed before pinning")
            return project
        intent = project.intent
        assert intent is not None
        marked = intent.with_pending(updated.pending_id, updated.record_id)
        progressed = replace(project, intent=marked, pending=updated)
        self.validate(progressed)
        if not updated.unpinned:
            return self.promote(progressed, write_scopes=write_scopes)
        return self._commit(project, ProjectMutation(intent=marked, pending=updated), write_scopes)

    def partial_snapshot(self, project: ProjectView, scope: InputScope) -> Snapshot:
        """Build an independent, fully pinned projection without changing the current Snapshot."""
        pending = self._required(project)
        selected = select_input_ids(scope, pending)
        if not selected:
            raise _error(ErrorCode.INVALID_SELECTION, "A partial Snapshot requires at least one selected input")
        if selected.intersection(pending.unpinned):
            raise _error(ErrorCode.UNPINNED_INPUT, "The selection includes an unpinned input")
        return pending.partial_snapshot(selected)

    def promote(
        self,
        project: ProjectView,
        *,
        write_scopes: tuple[WriteScope, ...] | None = None,
    ) -> ProjectView:
        """Commit a complete Snapshot, clear both markers, and remove obsolete Pending."""
        pending = self._required(project)
        if pending.unpinned:
            raise _error(ErrorCode.UNPINNED_INPUT, "Pending has unpinned inputs")
        intent = project.intent
        assert intent is not None
        mutation = ProjectMutation(intent=intent.with_pending(None, None), snapshot=pending.promote(), clear_pending=True)
        return self._commit(project, mutation, write_scopes)
