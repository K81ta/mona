"""Instrument the production project transaction for resolution tests."""

from contextlib import contextmanager
from unittest.mock import patch

from mona.contracts.common import WritePurpose
from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError
from mona.resolution.pending import load_project
from mona.storage import journal


class FileProjectTransaction(journal.ProjectJournal):
    def __init__(self, *, fail_after=None):
        self.fail_after = fail_after
        self.commits = []

    def view(self, files, *, workspace=None):
        return load_project(files, self, workspace=workspace)

    @contextmanager
    def begin(self, files, *, expected, write_scopes=()):
        with super().begin(files, expected=expected, write_scopes=write_scopes) as session:
            yield _ObservedSession(self, session, files, write_scopes)

    @contextmanager
    def interrupt_writes(self, files):
        if self.fail_after is None:
            yield
            return
        write = journal._atomic_write_at
        unlink = journal.os.unlink
        count = 0

        def interrupt(*, written):
            nonlocal count
            count += written
            if self.fail_after == count:
                self.fail_after = None
                raise InterruptedError("injected project metadata interruption")

        def write_then_interrupt(directory, name, data, *, overwrite):
            write(directory, name, data, overwrite=overwrite)
            interrupt(written=name != journal.PROJECT_JOURNAL)

        def unlink_then_interrupt(name, *, dir_fd=None):
            unlink(name, dir_fd=dir_fd)
            if name == files.pending and dir_fd is not None:
                interrupt(written=True)

        with (
            patch.object(journal, "_atomic_write_at", write_then_interrupt),
            patch.object(journal.os, "unlink", unlink_then_interrupt),
        ):
            yield


class _ObservedSession:
    def __init__(self, owner, session, files, write_scopes):
        self.owner = owner
        self.session = session
        self.files = files
        self.write_scopes = write_scopes
        self.mutation = None

    @property
    def revision(self):
        return self.session.revision

    def stage(self, mutation):
        names = (
            self.files.root / path
            for path, changed in (
                (self.files.intent, mutation.intent is not None),
                (self.files.snapshot, mutation.snapshot is not None),
                (self.files.pending, mutation.pending is not None or mutation.clear_pending),
            )
            if changed
        )
        scopes = tuple(scope for scope in self.write_scopes if scope.purpose is WritePurpose.PROJECT_METADATA)
        if scopes and any(not any(scope.permits(name) for scope in scopes) for name in names):
            raise OperationError(Diagnostic(ErrorCode.APPROVAL_MISMATCH, "Metadata write is outside the authorized scope"))
        self.session.stage(mutation)
        self.mutation = mutation

    def commit(self):
        with self.owner.interrupt_writes(self.files):
            revision = self.session.commit()
        self.owner.commits.append((self.files, self.write_scopes, self.mutation))
        return revision
