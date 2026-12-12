"""Directory-scoped project locks shared by metadata transactions."""

import hashlib
import os
from contextlib import contextmanager
from pathlib import Path
from threading import local

_held = local()


@contextmanager
def _windows_lock(project):
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateMutexW
    create.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    create.restype = wintypes.HANDLE
    wait = kernel.WaitForSingleObject
    wait.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    wait.restype = wintypes.DWORD
    release = kernel.ReleaseMutex
    release.argtypes = [wintypes.HANDLE]
    release.restype = wintypes.BOOL
    close = kernel.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL

    identity = hashlib.sha256(os.fsencode(os.path.normcase(Path(project).resolve()))).hexdigest()
    handle = create(None, False, f"Global\\mona-project-{identity}")
    if not handle:
        raise ctypes.WinError()
    try:
        # A timed wait allows Python to respond to an interrupt while waiting.
        while (status := wait(handle, 100)) == 0x102:  # WAIT_TIMEOUT
            pass
        if status not in {0, 0x80}:  # WAIT_OBJECT_0 or WAIT_ABANDONED
            raise ctypes.WinError()
        try:
            yield
        finally:
            if not release(handle):
                raise ctypes.WinError()
    finally:
        close(handle)


@contextmanager
def project_lock(project, *, write=True):
    """Take a shared or exclusive directory lock without creating a guard file."""
    if os.name == "nt":
        # Windows mutexes exclusively lock readers and writers.
        with _windows_lock(project):
            yield
        return
    import fcntl

    fd = os.open(project, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        identity = os.fstat(fd)
        key = (os.getpid(), identity.st_dev, identity.st_ino)
        try:
            held = _held.directories
        except AttributeError:
            held = _held.directories = {}
        if key in held:
            if write and not held[key]:
                raise RuntimeError("Cannot upgrade a shared project lock")
            yield
            return
        fcntl.flock(fd, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        held[key] = write
        try:
            yield
        finally:
            del held[key]
    finally:
        os.close(fd)
