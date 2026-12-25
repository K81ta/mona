"""Scoped reads and byte measurements shared by adoption adapters."""

from __future__ import annotations

import errno
import hashlib
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError
from mona.core.canonical import ValidationError, placement_path, relative_path
from mona.core.models import CHECKSUM_LENGTHS, Content
from mona.core.state import (
    _directory,
    _open_regular,
    _parent_directory,
    _still_at_path,
    _unchanged,
)
from mona.storage.locks import directory_fd


def adoption_error(code: ErrorCode, message: str) -> OperationError:
    return OperationError(Diagnostic(code, message))


def root_path(path: Path) -> Path:
    if ".." in path.parts:
        raise adoption_error(ErrorCode.INVALID_PATH, "Adoption scope contains a parent traversal")
    return path.absolute()


class ScopedFiles:
    """Open metadata and data beneath one authorized root without following symlinks."""

    def __init__(self, root: Path) -> None:
        self.root = root_path(root)

    def relative(self, path: Path | str, *, data: bool = False) -> str:
        try:
            candidate = Path(path)
            if candidate.is_absolute():
                candidate = candidate.relative_to(self.root)
            return (placement_path if data else relative_path)(candidate.as_posix())
        except (ValueError, TypeError):
            raise adoption_error(ErrorCode.INVALID_PATH, "An adoption path is outside its authorized scope") from None

    @contextmanager
    def open(self, relative: str) -> Iterator[tuple[BinaryIO, os.stat_result]]:
        relative_path(relative)
        try:
            with (
                directory_fd(self.root) as root,
                _parent_directory(root, relative) as (parent, name),
                _open_regular(parent, name) as (file, before),
            ):
                yield file, before
                if not _unchanged(parent, name, file.fileno(), before) or not _still_at_path(root, relative, before):
                    raise adoption_error(ErrorCode.PROJECT_CHANGED, "An adoption input changed while it was read")
        except OSError as exc:
            raise _file_error(exc) from None

    def read_text(self, relative: str) -> str:
        with self.open(relative) as (file, _):
            try:
                return file.read().decode("utf-8-sig")
            except UnicodeError:
                raise adoption_error(ErrorCode.INVALID_ARGUMENT, "Adoption metadata must be UTF-8") from None

    def stat(self, relative: str) -> os.stat_result:
        relative_path(relative)
        try:
            with directory_fd(self.root) as root, _parent_directory(root, relative) as (parent, name):
                info = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
                    raise adoption_error(ErrorCode.INVALID_PATH, "Adoption requires a regular file or directory")
                return info
        except OSError as exc:
            raise _file_error(exc) from None

    def exists(self, relative: str) -> bool:
        try:
            self.stat(relative)
        except OperationError as exc:
            if exc.diagnostic.code is ErrorCode.CONTENT_MISSING:
                return False
            raise
        return True

    def files(self, relative: str | None = None, *, data: bool = True) -> Iterator[str]:
        """Traverse a scope by descriptor, excluding symbolic links."""
        try:
            with directory_fd(self.root) as root:
                if relative is None:
                    yield from self._walk(root, "", data=data)
                else:
                    (placement_path if data else relative_path)(relative)
                    with _parent_directory(root, relative) as (parent, name):
                        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
                        if stat.S_ISDIR(info.st_mode):
                            with _directory(name, parent=parent) as directory:
                                yield from self._walk(directory, relative + "/", data=data)
                        elif stat.S_ISREG(info.st_mode):
                            yield relative
                        else:
                            raise adoption_error(ErrorCode.INVALID_PATH, "Adoption requires a regular file or directory")
        except OSError as exc:
            raise _file_error(exc) from None

    def _walk(self, directory: int, prefix: str, *, data: bool) -> Iterator[str]:
        with os.scandir(directory) as entries:
            for entry in sorted(entries, key=lambda entry: entry.name):
                path = prefix + entry.name
                try:
                    (placement_path if data else relative_path)(path)
                except ValidationError:
                    continue
                if entry.is_dir(follow_symlinks=False):
                    with _directory(entry.name, parent=directory) as child:
                        yield from self._walk(child, path + "/", data=data)
                elif entry.is_file(follow_symlinks=False):
                    yield path

    def measure(self, relative: str) -> tuple[Content, dict[str, str]]:
        checksums = {algorithm: hashlib.new(algorithm, usedforsecurity=False) for algorithm in CHECKSUM_LENGTHS}
        size = 0
        with self.open(relative) as (file, before):
            while block := file.read(1024 * 1024):
                size += len(block)
                if size > before.st_size:
                    raise adoption_error(ErrorCode.PROJECT_CHANGED, "An adoption input changed while it was measured")
                for hasher in checksums.values():
                    hasher.update(block)
        if size != before.st_size:
            raise adoption_error(ErrorCode.PROJECT_CHANGED, "An adoption input changed while it was measured")
        measured = {algorithm: hasher.hexdigest() for algorithm, hasher in checksums.items()}
        return Content(measured["sha256"], size), measured


def _file_error(exc: OSError) -> OperationError:
    if exc.errno == errno.ENOENT:
        return adoption_error(ErrorCode.CONTENT_MISSING, "An adoption input is missing")
    if exc.errno in {errno.ENOTDIR, errno.ELOOP, errno.EINVAL}:
        return adoption_error(ErrorCode.INVALID_PATH, "An adoption path traverses an unsafe file or directory")
    if exc.errno in {errno.EACCES, errno.EPERM}:
        return adoption_error(ErrorCode.PERMISSION_DENIED, "Permission to read an adoption input was denied")
    if exc.errno == errno.EAGAIN:
        return adoption_error(ErrorCode.PROJECT_CHANGED, "An adoption input changed while it was opened")
    return adoption_error(ErrorCode.IO_ERROR, "An adoption input could not be read")
