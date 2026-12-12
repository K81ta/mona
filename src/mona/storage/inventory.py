"""Deterministic file inventories and scoped byte measurements."""

from __future__ import annotations

import errno
import hashlib
import os
import stat
from collections.abc import Iterable
from pathlib import Path
from typing import BinaryIO

from mona.contracts.diagnostics import Diagnostic, ErrorCode
from mona.contracts.sources import EvidenceBasis
from mona.contracts.storage import (
    FileInventory,
    FileVerification,
    InventoryEntry,
    InventoryRequest,
    StoreQuery,
)
from mona.core.canonical import ValidationError, digest, relative_path
from mona.core.models import Content
from mona.core.state import (
    Availability,
    FileIdentity,
    Verification,
    _directory,
    _open_regular,
    _parent_directory,
    _stat_regular,
    _unchanged,
)
from mona.storage.locks import directory_fd


def inventory_from_entries(entries: Iterable[InventoryEntry]) -> FileInventory:
    """Canonicalize objective observations independently of their absolute root."""
    indexed: dict[str, Content] = {}
    for entry in entries:
        path = relative_path(entry.path)
        if not isinstance(entry.content, Content):
            raise ValidationError("An inventory entry requires measured Content")
        if path in indexed and indexed[path] != entry.content:
            raise ValidationError("Conflicting measurements for an inventory path")
        indexed[path] = entry.content
    ordered = tuple(InventoryEntry(path, indexed[path]) for path in sorted(indexed))
    payload = [{"path": entry.path, **entry.content.to_dict()} for entry in ordered]
    return FileInventory(digest("inventory", payload), ordered)


def _walk(directory: int, prefix: str, files: set[str]) -> None:
    with os.scandir(directory) as entries:
        for entry in entries:
            path = f"{prefix}/{entry.name}" if prefix else entry.name
            if entry.is_dir(follow_symlinks=False):
                with _directory(entry.name, parent=directory) as child:
                    _walk(child, relative_path(path), files)
            elif entry.is_file(follow_symlinks=False):
                files.add(relative_path(path))


def scoped_files(request: InventoryRequest) -> tuple[str, ...]:
    """List regular files under the given directory or explicit relative paths."""
    files: set[str] = set()
    with directory_fd(request.root) as root:
        if not request.paths:
            _walk(root, "", files)
        for path in sorted(set(map(relative_path, request.paths))):
            with _parent_directory(root, path) as (parent, name):
                mode = os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode
                if stat.S_ISDIR(mode):
                    with _directory(name, parent=parent) as child:
                        _walk(child, path, files)
                elif stat.S_ISREG(mode):
                    files.add(path)
                else:
                    raise ValidationError(
                        "An explicit inventory path must be a regular file or directory"
                    )
    return tuple(sorted(files))


def scoped_identity(root: Path, path: str) -> FileIdentity:
    """Observe just the named file and reject symlinks beneath the given root."""
    with (
        directory_fd(root) as fd,
        _parent_directory(fd, relative_path(path)) as (parent, name),
    ):
        return FileIdentity.from_stat(_stat_regular(parent, name))


def _measure(
    root: Path,
    path: str,
    algorithms: Iterable[str] = (),
    *,
    copy_to: BinaryIO | None = None,
) -> tuple[Content, FileIdentity, dict[str, str]]:
    hashers = {
        name: hashlib.new(name, usedforsecurity=False)
        for name in algorithms
        if name != "sha256"
    }
    sha256 = hashlib.sha256()
    read = 0
    with (
        directory_fd(root) as fd,
        _parent_directory(fd, path) as (parent, name),
        _open_regular(parent, name) as (stream, opened),
    ):
        while block := stream.read(1024 * 1024):
            read += len(block)
            if read > opened.st_size:
                break
            sha256.update(block)
            for hasher in hashers.values():
                hasher.update(block)
            if copy_to is not None:
                copy_to.write(block)
        if (
            read != opened.st_size
            or not _unchanged(parent, name, stream.fileno(), opened)
            or scoped_identity(root, path) != FileIdentity.from_stat(opened)
        ):
            raise OSError(errno.EAGAIN, "File changed during measurement")
    content = Content(sha256.hexdigest(), read)
    return (
        content,
        FileIdentity.from_stat(opened),
        {name: h.hexdigest() for name, h in hashers.items()},
    )


def measure_scoped_file(root: Path, path: str) -> Content:
    """Measure one regular file below an explicit root."""
    return _measure(root, relative_path(path))[0]


def measure_file(path: Path) -> Content:
    """Measure an explicitly authorized individual file."""
    return measure_scoped_file(path.parent, path.name)


def generate_inventory(request: InventoryRequest) -> FileInventory:
    paths = scoped_files(request)
    return inventory_from_entries(
        InventoryEntry(path, measure_scoped_file(request.root, path)) for path in paths
    )


def query_content(query: StoreQuery) -> Content | None:
    """Select a pin or byte identity supplied independently of the store."""
    if query.content is not None:
        return query.content
    if query.evidence is None or query.evidence.size is None:
        return None
    hashes = {
        check.checksum
        for check in query.evidence.checksums
        if check.algorithm == "sha256"
        and check.basis
        in {EvidenceBasis.CURRENT_UPSTREAM, EvidenceBasis.MEASURED_BYTES}
    }
    if len(hashes) == 1:
        return Content(next(iter(hashes)), query.evidence.size)
    return None


def verify_scoped_file(root: Path, path: str, *, expected: Content) -> FileVerification:
    """Report the result of a strict, read-only byte measurement."""
    try:
        measured = measure_scoped_file(root, path)
    except FileNotFoundError:
        return FileVerification(
            expected,
            Availability.MISSING,
            Verification.NOT_CHECKED,
            diagnostics=(
                Diagnostic(ErrorCode.CONTENT_MISSING, "The indexed file is missing."),
            ),
        )
    except (OSError, ValidationError) as exc:
        unsafe = isinstance(exc, ValidationError) or exc.errno in {
            errno.EINVAL,
            errno.ELOOP,
            errno.ENOTDIR,
        }
        availability = Availability.CONFLICT if unsafe else Availability.UNKNOWN
        if unsafe:
            code = ErrorCode.INVALID_PATH
        elif isinstance(exc, PermissionError):
            code = ErrorCode.PERMISSION_DENIED
        else:
            code = ErrorCode.IO_ERROR
        return FileVerification(
            expected,
            availability,
            Verification.UNKNOWN,
            diagnostics=(
                Diagnostic(code, "The indexed file could not be safely verified."),
            ),
        )
    if measured != expected:
        return FileVerification(
            expected,
            Availability.AVAILABLE,
            Verification.MISMATCH,
            measured,
            (
                Diagnostic(
                    ErrorCode.CONTENT_MISMATCH,
                    "The indexed bytes differ from the expected Content.",
                ),
            ),
        )
    return FileVerification(
        expected, Availability.AVAILABLE, Verification.VERIFIED, measured
    )
