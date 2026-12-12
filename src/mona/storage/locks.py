"""Shared filesystem locks and atomic metadata publication."""

from __future__ import annotations

import errno
import os
import stat
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from mona.core.canonical import _atomic_write_at
from mona.core.canonical import atomic_write as _portable_atomic_write
from mona.core.file_lock import project_lock
from mona.core.state import FileIdentity

__all__ = ["atomic_write", "directory_fd", "fsync_directory", "process_lock", "project_lock"]


@contextmanager
def directory_fd(path: Path, *, create: bool = False) -> Iterator[int]:
    """Open a directory by traversing real components from the filesystem root."""
    path = Path(path).absolute()
    if ".." in path.parts:
        raise ValueError("Directory access requires a normalized path")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        for component in path.parts[1:]:
            if create:
                try:
                    os.mkdir(component, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                else:
                    os.fsync(fd)
            child = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _lock_fd(fd: int, *, shared: bool) -> Iterator[None]:
    if os.name == "nt":
        import msvcrt

        # The byte-range lock works on an empty guard too. Windows readers
        # take an exclusive lock so every process uses the same primitive.
        while True:
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                break
            except OSError as exc:
                if exc.errno not in {errno.EACCES, errno.EDEADLK}:
                    raise
                time.sleep(0.05)
        try:
            yield
        finally:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        return

    import fcntl

    fcntl.flock(fd, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
    try:
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def process_lock(path: Path, *, shared: bool = False, create: bool = True) -> Iterator[None]:
    """Serialize across processes using a persistent, private guard file.

    With create=False, a shared lock opens an existing guard read-only.
    """
    path = Path(path)
    if path.name in {"", ".", ".."}:
        raise ValueError("Lock path requires a file name")
    flags = (os.O_RDONLY if shared and not create else os.O_RDWR) | getattr(os, "O_NONBLOCK", 0)
    if os.name == "posix":
        flags |= os.O_NOFOLLOW
        with directory_fd(path.parent) as parent:
            try:
                fd = os.open(path.name, flags, dir_fd=parent)
            except FileNotFoundError:
                if not create:
                    raise
                # Darwin's openat(O_CREAT) can report ENOENT when another
                # process wins creation. Open the winner without O_CREAT.
                try:
                    fd = os.open(path.name, flags | os.O_CREAT | os.O_EXCL, mode=0o600, dir_fd=parent)
                except FileExistsError:
                    fd = os.open(path.name, flags, dir_fd=parent)
    else:
        if path.is_symlink():
            raise OSError(errno.ELOOP, "Lock must be a regular file")
        if create:
            flags |= os.O_CREAT
        fd = os.open(path, flags | os.O_BINARY, mode=0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError(errno.EINVAL, "Lock must be a private regular file")
        with _lock_fd(fd, shared=shared):
            yield
    finally:
        os.close(fd)


def is_durable_recovery_path(path: Path) -> bool:
    return not any(part.startswith((".mona-stage-", ".mona-transfer-")) for part in path.parts)


class CopyLocks:
    """Hold live inode locks for the copies in a destructive operation."""

    def __init__(self, stack: ExitStack) -> None:
        self._stack = stack
        self._held: dict[tuple[str, str], bool] = {}

    def acquire(self, path: Path, *, shared: bool, expected: FileIdentity) -> bool:
        # Recovery paths may refer to another operation's own destination.
        # Never wait while holding a different copy's lock.
        if shared and not is_durable_recovery_path(path):
            return False
        try:
            import fcntl

            with ExitStack() as scope, directory_fd(path.parent) as parent:
                descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
                scope.callback(os.close, descriptor)
                opened = os.fstat(descriptor)
                if not stat.S_ISREG(opened.st_mode) or FileIdentity.from_stat(opened) != expected:
                    return False
                key = (expected.device, expected.inode)
                previous = self._held.get(key)
                if previous is None:
                    fcntl.flock(descriptor, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
                elif previous and not shared:
                    return False
                named = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                if FileIdentity.from_stat(named) != expected or FileIdentity.from_stat(os.fstat(descriptor)) != expected:
                    return False
                if previous is None:
                    self._held[key] = shared
                    self._stack.enter_context(scope.pop_all())
                return True
        except (ImportError, OSError, ValueError):
            return False


def fsync_directory(path: Path) -> None:
    """Flush a real directory after publishing or removing entries."""
    if os.name == "posix":
        with directory_fd(path) as fd:
            os.fsync(fd)


def atomic_write(path: Path, data: bytes, *, overwrite: bool = False) -> None:
    """Publish a complete file in an existing directory without symlink traversal."""
    path = Path(path)
    if path.name in {"", ".", ".."}:
        raise ValueError("Atomic write requires a file name")
    if os.name == "posix":
        with directory_fd(path.parent) as parent:
            _atomic_write_at(parent, path.name, data, overwrite=overwrite)
    else:
        _portable_atomic_write(path, data, overwrite=overwrite)
