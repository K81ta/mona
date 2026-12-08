"""Stage files with the destination's creation permissions."""

import errno
import os
import secrets
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO


def at(directory, name):
    return (name, directory) if isinstance(directory, int) else (directory / name, None)


def _chmod(fd, path, mode):
    if os.name == "nt":
        os.chmod(path, mode)
    else:
        os.fchmod(fd, mode)


def _open_private_directory(path, dir_fd):
    initial = os.stat(path, dir_fd=dir_fd, follow_symlinks=False)
    if not stat.S_ISDIR(initial.st_mode) or initial.st_uid != os.geteuid():
        raise OSError(errno.ESTALE, "Temporary directory changed during setup", path)
    private_mode = 0o700 | (initial.st_mode & stat.S_ISGID)
    flags = os.O_DIRECTORY | os.O_NOFOLLOW
    path_only = False
    try:
        fd = os.open(path, flags | os.O_RDONLY, dir_fd=dir_fd)
    except PermissionError:
        # An inherited owner ACL or the umask can remove even owner read access.
        if hasattr(os, "O_PATH"):
            fd = os.open(path, flags | os.O_PATH, dir_fd=dir_fd)
            path_only = True
        else:
            try:
                os.chmod(path, private_mode, dir_fd=dir_fd, follow_symlinks=False)
            except (NotImplementedError, ValueError):
                raise PermissionError(errno.EACCES, "Cannot set temporary directory permissions", path) from None
            fd = os.open(path, flags | os.O_RDONLY, dir_fd=dir_fd)
    try:
        info = os.fstat(fd)
        if not os.path.samestat(initial, info):
            raise OSError(errno.ESTALE, "Temporary directory changed during setup", path)
        if stat.S_IMODE(info.st_mode) != private_mode:
            if path_only:
                # Resolve the descriptor itself, independent of the directory's name.
                os.chmod(f"/proc/self/fd/{fd}", private_mode)
            else:
                os.fchmod(fd, private_mode)
    except BaseException:
        os.close(fd)
        raise
    return fd


@contextmanager
def _private_directory(parent, prefix):
    while True:
        path, dir_fd = at(parent, prefix + secrets.token_hex(16))
        try:
            os.mkdir(path, 0o700, dir_fd=dir_fd)
        except FileExistsError:
            continue
        break
    try:
        fd = _open_private_directory(path, dir_fd)
        try:
            yield fd
        finally:
            os.close(fd)
    finally:
        os.rmdir(path, dir_fd=dir_fd)


@dataclass(frozen=True)
class StagedFile:
    directory: int | Path
    name: str
    stream: BinaryIO
    mode: int

    def finish(self, mode=None):
        self.stream.flush()
        _chmod(self.stream.fileno(), at(self.directory, self.name)[0], self.mode if mode is None else mode)
        self.stream.close()


@contextmanager
def _staged_file(directory, *, prefix=None):
    windows = os.name == "nt"
    flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    while True:
        name = "data" if prefix is None else prefix + secrets.token_hex(16)
        path, dir_fd = at(directory, name)
        try:
            fd = os.open(path, flags, 0o600 if windows else 0o666, dir_fd=dir_fd)
        except FileExistsError:
            if prefix is None:
                raise
            continue
        break
    try:
        try:
            mode = stat.S_IMODE(os.fstat(fd).st_mode)
            if not windows:
                _chmod(fd, path, 0o600)
            stream = os.fdopen(fd, "w+b")
        except BaseException:
            os.close(fd)
            raise
        with stream:
            yield StagedFile(directory, name, stream, mode)
    finally:
        try:
            os.unlink(path, dir_fd=dir_fd)
        except FileNotFoundError:
            # Metadata publication moves the file out of this directory.
            pass


@contextmanager
def stage_file(parent, prefix):
    if os.name == "nt":
        # A direct child inherits the parent's DACL without an intermediary.
        with _staged_file(parent, prefix=prefix) as staged:
            yield staged
        return

    with _private_directory(parent, prefix) as directory, _staged_file(directory) as staged:
        yield staged
