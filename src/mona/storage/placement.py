"""Verified local placement for normal workspaces and exact analysis targets."""

from __future__ import annotations

import ctypes
import errno
import hashlib
import os
import secrets
import shutil
import stat
import sys
from collections.abc import Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, replace
from functools import cache
from pathlib import Path
from typing import Protocol

from mona.contracts.common import (
    ExecutionPolicy,
    ProjectFiles,
    WritePurpose,
    WriteScope,
    _path_key,
    _path_overlap,
)
from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError
from mona.contracts.storage import (
    LocatedContent,
    LookupStatus,
    MaterializationPlan,
    MaterializationRequest,
    MaterializationResult,
    Placement,
    PlacementAction,
    PlacementConstraints,
    PlacementMode,
    Storage,
    StorageTier,
    StoreLookup,
    StoreQuery,
)
from mona.core.canonical import ValidationError, canonicalize, placement_path
from mona.core.file_lock import project_lock
from mona.core.models import Content, LogicalInput
from mona.core.state import (
    STATE_DIRECTORY,
    STATE_FILENAME,
    FileIdentity,
    PlacementMethod,
    WorkspaceEntry,
    WorkspaceState,
    _open_regular,
)

if os.name == "posix":
    import fcntl

_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
_CHUNK_SIZE = 1024 * 1024
_FICLONE = 0x40049409
_EXACT_XATTR = "user.mona.exact"
_UNSUPPORTED = {errno.ENOSYS, errno.ENOTTY, errno.EOPNOTSUPP, errno.EINVAL, errno.EXDEV}
_CONFLICTS = {errno.EEXIST, errno.ENOTEMPTY, errno.ENOTDIR, errno.ELOOP, errno.EISDIR}
_PENDING = {PlacementAction.INSTALL, PlacementAction.REPAIR}
_FAILED = {PlacementAction.CONFLICT, PlacementAction.UNAVAILABLE}


class PlacementStage(Protocol):
    def record_file(self, identity: FileIdentity) -> None: ...

    def discard_file(self) -> bool: ...

    def owns_file(self, identity: FileIdentity) -> bool: ...


class PlacementBatch(Protocol):
    def track_stage(self, path: Path, parent_fd: int, stage_fd: int) -> AbstractContextManager[PlacementStage]: ...

    def restore_existing(self, placement: Placement, file_identity: FileIdentity) -> bool: ...

    def prepare_placement(self, placement: Placement, staged_identity: FileIdentity) -> None: ...

    def record_placement(self, placement: Placement, file_identity: FileIdentity) -> None: ...


class PlacementWorkspace(Protocol):
    """Workspace ownership and recovery hooks for normal local placement."""

    def state(self, target: Path) -> WorkspaceState | None: ...

    def mutation(
        self, target: Path, *, project: ProjectFiles | None = None,
    ) -> AbstractContextManager[None]: ...

    def placement_batch(self, target: Path, snapshot_id: str | None) -> AbstractContextManager[PlacementBatch]: ...


@dataclass(frozen=True, slots=True)
class _Choice:
    method: PlacementMethod
    location: LocatedContent

    @property
    def copies(self) -> bool:
        return self.method is PlacementMethod.COPY


@dataclass(slots=True)
class _Capacity:
    limits: PlacementConstraints
    strict: bool
    copied: int = 0

    def permits(self, size: int) -> bool:
        additional = self.limits.max_additional_storage_bytes
        temporary = self.limits.max_temporary_bytes
        return (
            (additional is None or self.copied + size <= additional)
            and (temporary is None or (self.copied if self.strict else 0) + size <= temporary)
        )


def _fail(code: ErrorCode, message: str) -> OperationError:
    return OperationError(Diagnostic(code, message))


def _io_diagnostic(error: OSError) -> Diagnostic:
    if error.errno in _CONFLICTS:
        return Diagnostic(ErrorCode.PATH_CONFLICT, "A placement path is occupied or has an unsafe type")
    if error.errno in {errno.EACCES, errno.EPERM, errno.EROFS}:
        return Diagnostic(ErrorCode.PERMISSION_DENIED, "The filesystem denied a placement operation")
    if error.errno in {errno.ENOSPC, errno.EDQUOT}:
        return Diagnostic(ErrorCode.BUDGET_EXCEEDED, "The filesystem has insufficient placement capacity")
    return Diagnostic(ErrorCode.IO_ERROR, "The filesystem could not complete a placement operation")


def _blocked(placement: Placement, action: PlacementAction, *diagnostics: Diagnostic) -> Placement:
    return replace(
        placement, action=action, method=None, location=None, additional_bytes=None,
        diagnostics=tuple(replace(d, logical_input_id=placement.logical_input_id) for d in diagnostics),
    )


def _unpublished(rows: tuple[Placement, ...]) -> tuple[Placement, ...]:
    return tuple(
        _blocked(row, PlacementAction.UNAVAILABLE, Diagnostic(
            ErrorCode.TRANSACTION_CONFLICT, "The placement was not published",
        )) if row.action in _PENDING else row
        for row in rows
    )


@contextmanager
def _nearest(path: Path) -> Iterator[tuple[int, tuple[str, ...]]]:
    """Hold a no-follow descriptor to the closest existing directory."""
    fd = os.open(path.anchor, _DIR_FLAGS)
    parts = path.parts[1:]
    try:
        for index, part in enumerate(parts):
            try:
                child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                yield fd, parts[index:]
                return
            os.close(fd)
            fd = child
        yield fd, ()
    finally:
        os.close(fd)


@contextmanager
def _descend(parent: int, parts: tuple[str, ...]) -> Iterator[int]:
    fd = os.dup(parent)
    try:
        for part in parts:
            try:
                os.mkdir(part, 0o755, dir_fd=fd)
                os.fsync(fd)
            except FileExistsError:
                pass
            child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _same_directory(path: Path, fd: int) -> bool:
    try:
        with _nearest(path) as (current, remaining):
            return not remaining and os.path.samestat(os.fstat(current), os.fstat(fd))
    except OSError:
        return False


def _stat_entry(parent: int, name: str) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None


@contextmanager
def _private_stage(parent: int, *, managed: bool = False) -> Iterator[tuple[int, str]]:
    while True:
        name = f".mona-stage-{secrets.token_hex(16)}"
        try:
            os.mkdir(name, 0o700, dir_fd=parent)
            break
        except FileExistsError:
            continue
    fd = os.open(name, _DIR_FLAGS, dir_fd=parent)
    try:
        if managed:
            os.fsync(parent)
        yield fd, name
    finally:
        try:
            named = _stat_entry(parent, name)
            if not managed and named is not None and os.path.samestat(named, os.fstat(fd)):
                shutil.rmtree(name, dir_fd=parent)
        finally:
            os.close(fd)


def _staging_scopes(constraints: PlacementConstraints) -> tuple[WriteScope, ...]:
    purposes = {WritePurpose.STAGING, WritePurpose.PLACEMENT_STAGING}
    return tuple(scope for scope in constraints.write_scopes if scope.purpose in purposes)


@contextmanager
def _stage_parent(
    anchor: int, constraints: PlacementConstraints, *, exclude: Path | None = None,
) -> Iterator[tuple[int, Path | None]]:
    scopes = _staging_scopes(constraints)
    if not scopes:
        yield anchor, None
        return
    device = os.fstat(anchor).st_dev
    for scope in scopes:
        if not scope.recursive:
            continue
        for relative in scope.paths:
            allowed = scope.root / relative
            if exclude is not None and _path_key(allowed)[:len(exclude.parts)] == _path_key(exclude):
                continue
            with ExitStack() as stack:
                try:
                    parent, remaining = stack.enter_context(_nearest(allowed))
                    if os.fstat(parent).st_dev != device:
                        continue
                    directory = stack.enter_context(_descend(parent, remaining))
                    if os.fstat(directory).st_dev != device or not _same_directory(allowed, directory):
                        continue
                except OSError as exc:
                    if exc.errno in _CONFLICTS:
                        continue
                    raise
                yield directory, allowed
                return
    raise _fail(
        ErrorCode.APPROVAL_MISMATCH,
        "No approved recursive staging directory is available on the destination filesystem",
    )


def _validate_request(request: MaterializationRequest) -> dict[str, tuple[str, ...]]:
    if os.name != "posix" or not hasattr(os, "O_NOFOLLOW"):
        raise _fail(ErrorCode.IO_ERROR, "Safe placement requires POSIX no-follow directory descriptors")
    scope = request.write_scope
    if not isinstance(request.mode, PlacementMode) or (
        request.requested_method is not None and not isinstance(request.requested_method, PlacementMethod)
    ):
        raise ValidationError("Unknown placement mode or method")
    if request.mode is PlacementMode.STRICT and request.target == Path(request.target.anchor):
        raise ValidationError("A filesystem root cannot be an exact placement target")
    if request.project is not None:
        target = _path_key(request.target)
        for metadata in request.project.protected_paths:
            protected = _path_key(metadata)
            if target[:len(protected)] == protected:
                raise ValidationError("Placement target intersects project metadata")
            if request.mode is PlacementMode.STRICT and _path_overlap(target, protected):
                raise ValidationError("Exact placement target contains project metadata")

    if len({item.id for item in request.inputs.inputs}) != len(scope.paths):
        raise ValidationError("Duplicate materialization Logical Input ID")

    directories: dict[str, set[str]] = {"": set()}
    occupied: set[str] = set()
    aliases: dict[tuple[str, ...], Path] = {}
    for path in scope.paths:
        relative = Path(path)
        for parent in (relative, *relative.parents[:-1]):
            key = _path_key(parent)
            if aliases.setdefault(key, parent) != parent:
                raise ValidationError("Materialization paths have incompatible directory aliases")
        occupied.add(path)
        for parent in reversed(relative.parents):
            prefix = parent.as_posix() if parent != Path(".") else ""
            child = relative.parts[len(parent.parts)]
            directories.setdefault(prefix, set()).add(child)
    if occupied.intersection(directories):
        raise ValidationError("Materialization paths overlap")
    return {path: tuple(sorted(children)) for path, children in directories.items()}


def _permitted(request: MaterializationRequest, constraints: PlacementConstraints) -> bool:
    scopes = tuple(scope for scope in constraints.write_scopes if scope.purpose is WritePurpose.MATERIALIZATION)
    files = {scope.root / path for scope in scopes for path in scope.paths}
    directories: dict[Path, set[Path]] = {}
    for scope in scopes:
        if scope.recursive:
            for path in scope.paths:
                directories.setdefault(scope.root / path, set()).add(scope.root)
    for item in request.inputs.inputs:
        destination = request.target / item.path
        if destination not in files and not any(
            _portable_below(destination, root)
            for parent in destination.parents for root in directories.get(parent, ())
        ):
            return False
    return True


def _portable_below(destination: Path, root: Path) -> bool:
    try:
        placement_path(destination.relative_to(root).as_posix())
    except ValidationError:
        return False
    return True


def _validate_staging(request: MaterializationRequest, constraints: PlacementConstraints) -> None:
    data = {_path_key(request.target / item.path) for item in request.inputs.inputs}
    if request.project is not None:
        data.update(_path_key(path) for path in request.project.protected_paths if path.name != STATE_DIRECTORY)
        data.add(_path_key(request.project.root / STATE_DIRECTORY / STATE_FILENAME))
    for scope in _staging_scopes(constraints):
        for path in scope.paths:
            staging = scope.root / path
            if any(_path_key(parent) in data for parent in (staging, *staging.parents)):
                raise _fail(ErrorCode.APPROVAL_MISMATCH, "The staging scope intersects a declared data or metadata file")


def _readonly(fd: int) -> bool:
    return bool(os.fstatvfs(fd).f_flag & os.ST_RDONLY)


def _readonly_source(location: LocatedContent, fd: int) -> bool:
    if not location.trusted_readonly or location.tier is not StorageTier.SHARED_POOL or not _readonly(fd):
        return False
    for directory in location.path.parents:
        with _nearest(directory) as (parent, remaining):
            if remaining:
                return False
            if not _readonly(parent) and os.access(".", os.W_OK | os.X_OK, dir_fd=parent, effective_ids=True):
                return False
    return True


def _valid_location(location: LocatedContent, expected: Content, policy: ExecutionPolicy) -> bool:
    return (
        location.path.is_absolute()
        and ".." not in location.path.parts
        and location.status in {LookupStatus.VERIFIED_RECORD, LookupStatus.NEEDS_VERIFICATION}
        and location.content in {None, expected}
        and (location.tier is not StorageTier.PRIVATE_CACHE or policy.use_private_cache)
        and (location.tier is not StorageTier.SHARED_POOL or policy.use_shared_pools)
    )


@contextmanager
def _source(location: LocatedContent, expected: Content):
    with _nearest(location.path.parent) as (parent, remaining):
        if remaining:
            raise FileNotFoundError(errno.ENOENT, "The placement source is missing")
        with _open_regular(parent, location.path.name) as (file, info):
            if info.st_size != expected.size:
                raise _fail(ErrorCode.CONTENT_MISMATCH, "The placement source size differs from its Content pin")
            yield file, info


def _source_unchanged(location: LocatedContent, original: os.stat_result, fd: int) -> bool:
    with _nearest(location.path.parent) as (parent, remaining):
        named = None if remaining else _stat_entry(parent, location.path.name)
    identity = FileIdentity.from_stat(original)
    return named is not None and identity == FileIdentity.from_stat(named) == FileIdentity.from_stat(os.fstat(fd))


def _measure(source, expected: Content, output=None) -> None:
    digest = hashlib.sha256()
    count = 0
    while block := source.read(_CHUNK_SIZE):
        count += len(block)
        if count > expected.size:
            break
        digest.update(block)
        if output is not None:
            output.write(block)
    if count != expected.size or digest.hexdigest() != expected.sha256:
        raise _fail(ErrorCode.CONTENT_MISMATCH, "The measured bytes differ from their Content pin")


def _reflinks_supported() -> bool:
    return sys.platform in {"linux", "darwin"}


@cache
def _libc() -> ctypes.CDLL:
    return ctypes.CDLL(None, use_errno=True)


def _clone(source_fd: int, directory: int, name: str, stage: PlacementStage | None = None) -> None:
    if sys.platform == "linux":
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        try:
            if stage is not None:
                _record_stage_node(stage, directory, os.fstat(fd))
            fcntl.ioctl(fd, _FICLONE, source_fd)
        finally:
            os.close(fd)
        return
    if sys.platform == "darwin":
        clone = getattr(_libc(), "fclonefileat", None)
        if clone is not None:
            # CLONE_NOOWNERCOPY makes the staged clone independent of the source owner.
            if clone(source_fd, directory, os.fsencode(name), 2) != 0:
                error = ctypes.get_errno()
                raise OSError(error, os.strerror(error))
            if stage is not None:
                _record_stage_node(stage, directory, os.stat(name, dir_fd=directory, follow_symlinks=False))
            return
    raise OSError(errno.EOPNOTSUPP, "Copy-on-write placement is unavailable")


def _rename_noreplace(source: int, old: str, destination: int, new: str) -> None:
    libc = _libc()
    if sys.platform == "linux":
        rename = getattr(libc, "renameat2", None)
        no_replace = 1  # RENAME_NOREPLACE
    elif sys.platform == "darwin":
        rename = getattr(libc, "renameatx_np", None)
        no_replace = 4  # RENAME_EXCL
    else:
        rename = None
    if rename is None:
        raise OSError(errno.ENOSYS, "An exclusive rename is unavailable")
    if rename(source, os.fsencode(old), destination, os.fsencode(new), no_replace) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def _publish_file(source: int, old: str, destination: int, new: str) -> None:
    _rename_noreplace(source, old, destination, new)
    os.fsync(destination)


def _exact_marker(request: MaterializationRequest, directory: int) -> bytes:
    info = os.fstat(directory)
    rows = sorted((item.id, item.path, item.content.sha256, item.content.size) for item in request.inputs.inputs)
    data = canonicalize({"device": str(info.st_dev), "inode": str(info.st_ino), "inputs": rows})
    return hashlib.sha256(data).hexdigest().encode("ascii")


def _exact_xattr(directory: int, value: bytes | None = None) -> bytes | None:
    try:
        if hasattr(os, "getxattr"):
            if value is None:
                return os.getxattr(directory, _EXACT_XATTR)
            os.setxattr(directory, _EXACT_XATTR, value)
        elif sys.platform == "darwin":
            libc = _libc()
            name = os.fsencode(_EXACT_XATTR)
            if value is None:
                buffer = ctypes.create_string_buffer(64)
                libc.fgetxattr.restype = ctypes.c_ssize_t
                size = libc.fgetxattr(directory, name, buffer, ctypes.c_size_t(len(buffer)), 0, 0)
                if size < 0:
                    raise OSError(ctypes.get_errno(), "Cannot read exact placement metadata")
                return buffer.raw[:size]
            if libc.fsetxattr(directory, name, value, ctypes.c_size_t(len(value)), 0, 0) != 0:
                raise OSError(ctypes.get_errno(), "Cannot write exact placement metadata")
    except OSError as exc:
        if exc.errno not in _UNSUPPORTED | {errno.ENODATA, errno.ERANGE, getattr(errno, "ENOATTR", errno.ENODATA)}:
            raise
    return None


def _matches_root(info: os.stat_result, expected: os.stat_result) -> bool:
    return (
        FileIdentity.from_stat(info) == FileIdentity.from_stat(expected)
        and (info.st_uid, info.st_gid, info.st_mode) == (expected.st_uid, expected.st_gid, expected.st_mode)
    )


def _prepare_empty_root(directory: int, expected: os.stat_result) -> None:
    current = os.fstat(directory)
    if (current.st_uid, current.st_gid) != (expected.st_uid, expected.st_gid):
        os.fchown(directory, expected.st_uid, expected.st_gid)
    os.fchmod(directory, 0o700 | (expected.st_mode & stat.S_ISGID))


def _xattrs(directory: int) -> dict[str, bytes]:
    try:
        return {name: os.getxattr(directory, name) for name in os.listxattr(directory) if name != _EXACT_XATTR}
    except OSError as exc:
        if exc.errno not in {errno.ENOTSUP, errno.EOPNOTSUPP}:
            raise
        return {}


def _darwin_has_directory_metadata(directory: int) -> bool:
    libc = _libc()
    libc.acl_get_fd.restype = ctypes.c_void_p
    libc.acl_free.argtypes = [ctypes.c_void_p]
    ctypes.set_errno(0)
    acl = libc.acl_get_fd(directory)
    if acl:
        # Darwin uses a distinguished pointer value for an absent ACL.
        if acl != ctypes.c_void_p(-1).value:
            libc.acl_free(acl)
            return True
    elif ctypes.get_errno() not in {0, errno.ENOENT, errno.ENOTSUP, errno.EOPNOTSUPP}:
        raise OSError(ctypes.get_errno(), "Cannot read exact target ACL")
    libc.flistxattr.restype = ctypes.c_ssize_t
    size = libc.flistxattr(directory, None, ctypes.c_size_t(0), 0)
    if size < 0:
        error = ctypes.get_errno()
        if error not in {errno.ENOTSUP, errno.EOPNOTSUPP}:
            raise OSError(error, "Cannot list exact target metadata")
    if size <= 0:
        return False
    names = ctypes.create_string_buffer(size)
    size = libc.flistxattr(directory, names, ctypes.c_size_t(size), 0)
    if size < 0:
        raise OSError(ctypes.get_errno(), "Cannot read exact target metadata names")
    return any(name not in {b"", os.fsencode(_EXACT_XATTR)} for name in names.raw[:size].split(b"\0"))


def _preserve_empty_root(anchor: int, name: str, staged: int, expected: os.stat_result) -> None:
    original = os.open(name, _DIR_FLAGS, dir_fd=anchor)
    try:
        if not _matches_root(os.fstat(original), expected):
            raise _fail(ErrorCode.PATH_CONFLICT, "The exact target changed before publication")
        if getattr(expected, "st_flags", 0):
            raise _fail(ErrorCode.PERMISSION_DENIED, "The exact target has filesystem flags that cannot be preserved")
        if hasattr(os, "listxattr"):
            attributes = _xattrs(original)
            staged_attributes = _xattrs(staged)
            for attribute in staged_attributes.keys() - attributes.keys():
                os.removexattr(staged, attribute)
            os.fchmod(staged, stat.S_IMODE(expected.st_mode))
            staged_attributes = _xattrs(staged)
            for attribute, value in attributes.items():
                if staged_attributes.get(attribute) != value:
                    os.setxattr(staged, attribute, value)
            if _xattrs(staged) != attributes:
                raise _fail(ErrorCode.PERMISSION_DENIED, "The exact target attributes cannot be preserved")
        else:
            if sys.platform != "darwin" or any(_darwin_has_directory_metadata(fd) for fd in (original, staged)):
                raise _fail(ErrorCode.PERMISSION_DENIED, "The exact target ACL or attributes cannot be preserved")
            os.fchmod(staged, stat.S_IMODE(expected.st_mode))
        current = os.fstat(staged)
        if (current.st_uid, current.st_gid, current.st_mode) != (expected.st_uid, expected.st_gid, expected.st_mode):
            raise _fail(ErrorCode.PERMISSION_DENIED, "The exact target owner, group or mode cannot be preserved")
    finally:
        os.close(original)


def _exact_layout(directory: int, layout: dict[str, tuple[str, ...]], relative: str = "") -> bool:
    entries = layout[relative]
    if set(os.listdir(directory)) != set(entries):
        return False
    for entry in entries:
        path = f"{relative}/{entry}" if relative else entry
        if path in layout:
            child = os.open(entry, _DIR_FLAGS, dir_fd=directory)
            try:
                if not _exact_layout(child, layout, path):
                    return False
            finally:
                os.close(child)
    return True


def _destination(target: Path, item: LogicalInput) -> tuple[int, os.stat_result | None]:
    path = target / item.path
    with _nearest(path.parent) as (parent, remaining):
        return os.fstat(parent).st_dev, None if remaining else _stat_entry(parent, path.name)


def _choices(
    item: LogicalInput, locations: tuple[LocatedContent, ...], device: int,
    request: MaterializationRequest, policy: ExecutionPolicy,
) -> tuple[_Choice, ...]:
    ranked: dict[PlacementMethod, list[_Choice]] = {
        PlacementMethod.REFLINK: [], PlacementMethod.SYMLINK: [],
        PlacementMethod.COPY: [], PlacementMethod.REGISTERED: [],
    }
    for location in locations:
        if not _valid_location(location, item.content, policy):
            continue
        try:
            with _nearest(location.path.parent) as (parent, remaining):
                info = None if remaining else _stat_entry(parent, location.path.name)
                if info is None or not stat.S_ISREG(info.st_mode) or info.st_size != item.content.size:
                    continue
                methods = []
                if device == info.st_dev and _reflinks_supported():
                    methods.append(PlacementMethod.REFLINK)
                if location.trusted_readonly and location.tier is StorageTier.SHARED_POOL:
                    with _open_regular(parent, location.path.name) as (file, _):
                        if _readonly_source(location, file.fileno()):
                            methods.append(PlacementMethod.SYMLINK)
                if policy.allow_copy:
                    methods.append(PlacementMethod.COPY)
                if request.mode is PlacementMode.NORMAL and location.tier is StorageTier.REGISTERED:
                    methods.append(PlacementMethod.REGISTERED)
                for method in methods:
                    if request.requested_method == method or (
                        request.requested_method is None and method is not PlacementMethod.REGISTERED
                    ):
                        ranked[method].append(_Choice(method, location))
        except OSError:
            continue
    return tuple(choice for bucket in ranked.values() for choice in bucket)


def _unavailable(
    request: MaterializationRequest, policy: ExecutionPolicy, locations: tuple[LocatedContent, ...],
) -> Diagnostic:
    method = request.requested_method
    if method is PlacementMethod.COPY and not policy.allow_copy:
        return Diagnostic(ErrorCode.COPY_DISABLED, "Full copies are disabled by the placement policy")
    if method is PlacementMethod.HARDLINK:
        return Diagnostic(ErrorCode.PRIVACY_RESTRICTION, "A hardlink cannot isolate workspace writes")
    if method is PlacementMethod.SYMLINK:
        return Diagnostic(ErrorCode.POOL_UNTRUSTED, "A symlink requires a trusted and stable read-only pool")
    if method is PlacementMethod.REGISTERED and request.mode is PlacementMode.STRICT:
        return Diagnostic(ErrorCode.INVALID_ARGUMENT, "Exact placement requires files within the target")
    if not policy.allow_copy and method is None and locations:
        return Diagnostic(ErrorCode.COPY_DISABLED, "No permitted placement without a full copy is available")
    return Diagnostic(ErrorCode.CONTENT_MISSING, "No usable local source supports the requested placement")


def _registered(choice: _Choice, expected: Content) -> None:
    with _source(choice.location, expected) as (file, original):
        _measure(file, expected)
        if not _source_unchanged(choice.location, original, file.fileno()):
            raise _fail(ErrorCode.CONTENT_MISMATCH, "The registered source changed during verification")


def _record_stage_node(stage: PlacementStage, directory: int, info: os.stat_result) -> None:
    os.fsync(directory)
    stage.record_file(FileIdentity.from_stat(info))


def _stage_choice(
    choice: _Choice, expected: Content, directory: int, name: str, stage: PlacementStage | None = None,
) -> FileIdentity:
    with _source(choice.location, expected) as (source, original):
        if choice.method is PlacementMethod.COPY:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            fd = os.open(name, flags, 0o600, dir_fd=directory)
            with os.fdopen(fd, "wb") as destination:
                if stage is not None:
                    _record_stage_node(stage, directory, os.fstat(destination.fileno()))
                _measure(source, expected, destination)
                destination.flush()
                os.fsync(destination.fileno())
        elif choice.method is PlacementMethod.REFLINK:
            if stage is None:
                _clone(source.fileno(), directory, name)
            else:
                _clone(source.fileno(), directory, name, stage)
            with _open_regular(directory, name) as (destination, _):
                _measure(destination, expected)
                os.fchmod(destination.fileno(), 0o600)
                os.fsync(destination.fileno())
        else:
            if not _readonly_source(choice.location, source.fileno()):
                raise _fail(ErrorCode.POOL_UNTRUSTED, "The symlink source is outside a stable read-only pool")
            _measure(source, expected)
            os.symlink(choice.location.path, name, dir_fd=directory)
            if stage is not None:
                _record_stage_node(stage, directory, os.stat(name, dir_fd=directory, follow_symlinks=False))
        if not _source_unchanged(choice.location, original, source.fileno()):
            raise _fail(ErrorCode.CONTENT_MISMATCH, "The placement source changed during verification")
    info = os.stat(name, dir_fd=directory, follow_symlinks=False)
    identity = FileIdentity.from_stat(info)
    if stage is not None and not stage.owns_file(identity):
        raise _fail(ErrorCode.PATH_CONFLICT, "The named placement stage differs from its recorded inode")
    os.fsync(directory)
    return identity


def _verify_existing(
    target: Path, item: LogicalInput, locations: tuple[LocatedContent, ...],
) -> tuple[FileIdentity, LocatedContent | None]:
    path = target / item.path
    with _nearest(path.parent) as (parent, remaining):
        if remaining:
            raise _fail(ErrorCode.PATH_CONFLICT, "The destination changed during verification")
        info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        identity = FileIdentity.from_stat(info)
        location = None
        if stat.S_ISLNK(info.st_mode):
            link = os.readlink(path.name, dir_fd=parent)
            for candidate in locations:
                if str(candidate.path) == link and candidate.trusted_readonly:
                    with _source(candidate, item.content) as (file, initial):
                        if not _readonly_source(candidate, file.fileno()):
                            continue
                        _measure(file, item.content)
                        if _source_unchanged(candidate, initial, file.fileno()):
                            location = candidate
                            break
            if location is None:
                raise _fail(ErrorCode.PATH_CONFLICT, "The destination symlink lacks a stable read-only source")
        elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            with _open_regular(parent, path.name) as (file, opened):
                if FileIdentity.from_stat(opened) != identity:
                    raise _fail(ErrorCode.PATH_CONFLICT, "The destination changed during verification")
                _measure(file, item.content)
                if FileIdentity.from_stat(os.fstat(file.fileno())) != identity:
                    raise _fail(ErrorCode.PATH_CONFLICT, "The destination changed during verification")
        else:
            raise _fail(ErrorCode.PATH_CONFLICT, "The destination is not an independent regular file")
        if not _same_directory(path.parent, parent) or (
            FileIdentity.from_stat(os.stat(path.name, dir_fd=parent, follow_symlinks=False)) != identity
        ):
            raise _fail(ErrorCode.PATH_CONFLICT, "The destination changed during verification")
        return identity, location


def _selected(placement: Placement, choice: _Choice) -> Placement:
    return replace(
        placement, method=choice.method, location=choice.location,
        additional_bytes=placement.content.size if choice.copies else 0, diagnostics=(),
    )


class PlacementEngine:
    """Plan with metadata and publish only verified, write-scoped inputs."""

    def __init__(self, storage: Storage, *, workspace: PlacementWorkspace | None = None) -> None:
        self.storage = storage
        self.workspace = workspace

    def plan(self, request: MaterializationRequest, *, policy: ExecutionPolicy) -> MaterializationPlan:
        return self.plan_with_lookups(request, policy=policy, lookups={})

    def plan_with_lookups(
        self, request: MaterializationRequest, *, policy: ExecutionPolicy, lookups: dict[str, StoreLookup],
    ) -> MaterializationPlan:
        try:
            result, _ = self._plan(request, policy, lookups)
            return result
        except ValidationError:
            diagnostic = Diagnostic(ErrorCode.INVALID_PATH, "The requested materialization paths are invalid")
        except OperationError as exc:
            diagnostic = exc.diagnostic
        except OSError as exc:
            diagnostic = _io_diagnostic(exc)
        return MaterializationPlan(request, (), (diagnostic,))

    def _plan(
        self, request: MaterializationRequest, policy: ExecutionPolicy,
        lookups: dict[str, StoreLookup] | None = None,
    ) -> tuple[MaterializationPlan, dict[str, StoreLookup]]:
        layout = _validate_request(request)
        items = request.inputs.inputs
        observations: dict[str, tuple[int, os.stat_result | None]] = {}
        errors: dict[str, Diagnostic] = {}
        with _nearest(request.target) as (root, remaining):
            if not remaining and request.mode is PlacementMode.STRICT and os.listdir(root):
                if any(item.content is None for item in items) or _exact_xattr(root) != _exact_marker(request, root):
                    raise _fail(ErrorCode.PATH_CONFLICT, "The exact target is not a matching dedicated placement")
                if not _exact_layout(root, layout):
                    raise _fail(ErrorCode.PATH_CONFLICT, "The exact target contains unexpected or missing entries")
            state = self.workspace.state(request.target) if (
                self.workspace is not None and not remaining and request.mode is PlacementMode.NORMAL
            ) else None

        released = {entry.input_id: entry for entry in state.entries if entry.released} if state is not None else {}
        queries = []
        for item in items:
            if item.content is None or (item.id in released and not request.restore_released):
                continue
            try:
                device, info = _destination(request.target, item)
                observations[item.id] = (device, info)
                if info is None or stat.S_ISLNK(info.st_mode):
                    queries.append(StoreQuery(item.id, content=item.content))
            except OSError as exc:
                errors[item.id] = _io_diagnostic(exc)
        lookups = lookups if lookups is not None else {}
        missing = tuple(query for query in queries if query.key not in lookups)
        if missing:
            lookups = lookups | {row.key: row for row in self.storage.find(missing, policy=policy)}
        rows = tuple(
            self._plan_item(
                request, policy, item, released.get(item.id), observations.get(item.id),
                lookups[item.id].locations if item.id in lookups else (), errors.get(item.id),
                lookups[item.id].diagnostics if item.id in lookups else (),
            )
            for item in items
        )
        return MaterializationPlan(request, rows), lookups

    def _plan_item(
        self, request: MaterializationRequest, policy: ExecutionPolicy, item: LogicalInput,
        released: WorkspaceEntry | None, observed: tuple[int, os.stat_result | None] | None,
        locations: tuple[LocatedContent, ...], error: Diagnostic | None, diagnostics: tuple[Diagnostic, ...],
    ) -> Placement:
        row = Placement(item.id, item.path, PlacementAction.INSTALL, None, item.content)
        if released is not None and not request.restore_released:
            return replace(row, action=PlacementAction.SKIP_RELEASED, additional_bytes=0)
        if item.content is None:
            return _blocked(row, PlacementAction.UNAVAILABLE, Diagnostic(ErrorCode.UNPINNED_INPUT, "Placement needs fixed Content"))
        if error is not None:
            return _blocked(row, PlacementAction.CONFLICT, error)
        device, info = observed
        if info is not None:
            if not stat.S_ISLNK(info.st_mode) and (
                not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != item.content.size
            ):
                return _blocked(
                    row, PlacementAction.CONFLICT,
                    Diagnostic(ErrorCode.PATH_CONFLICT, "The destination conflicts with an independent file of the pinned size"),
                )
            return replace(row, action=PlacementAction.KEEP, method=PlacementMethod.EXISTING, additional_bytes=0)
        if released is not None:
            row = replace(row, action=PlacementAction.REPAIR)
        choices = _choices(item, locations, device, request, policy)
        if not choices:
            return _blocked(row, PlacementAction.UNAVAILABLE, _unavailable(request, policy, locations), *diagnostics)
        selected = _selected(row, choices[0])
        if request.requested_method is None and any(choice.copies for choice in choices):
            # A read-only plan cannot test same-filesystem cloning by writing a probe.
            selected = replace(selected, additional_bytes=item.content.size)
        return selected

    def materialize(
        self, plan: MaterializationPlan, *, policy: ExecutionPolicy, constraints: PlacementConstraints,
    ) -> MaterializationResult:
        request = plan.request
        try:
            layout = _validate_request(request)
            expected = {(item.id, item.path, item.content) for item in request.inputs.inputs}
            planned = {(row.logical_input_id, row.path, row.content) for row in plan.placements}
            if plan.placements and (expected != planned or len(plan.placements) != len(expected)):
                raise _fail(ErrorCode.APPROVAL_MISMATCH, "The placement plan differs from the requested inputs")
            # Check the complete batch, including KEEP, before creating a staging file.
            if not _permitted(request, constraints):
                raise _fail(ErrorCode.APPROVAL_MISMATCH, "A placement path falls outside the approved write scope")
            _validate_staging(request, constraints)
            capacity = _Capacity(constraints, request.mode is PlacementMode.STRICT)
            if capacity.strict:
                return self._materialize_exact(request, policy, capacity, layout)
            return self._materialize_normal(request, policy, capacity)
        except ValidationError:
            diagnostic = Diagnostic(ErrorCode.INVALID_PATH, "The requested materialization paths are invalid")
        except OperationError as exc:
            diagnostic = exc.diagnostic
        except OSError as exc:
            diagnostic = _io_diagnostic(exc)
        attempted = _unpublished(plan.placements)
        return MaterializationResult(attempted, False, (diagnostic,))

    def _materialize_normal(
        self, request: MaterializationRequest, policy: ExecutionPolicy, capacity: _Capacity,
    ) -> MaterializationResult:
        try:
            initial, lookups = self._plan(request, policy)
        except OperationError as exc:
            if self.workspace is None or exc.diagnostic.code is not ErrorCode.RECOVERY_REQUIRED:
                raise
            with self.workspace.mutation(request.target, project=request.project):
                pass
            initial, lookups = self._plan(request, policy)
        lock = nullcontext()
        if self.workspace is not None:
            with _nearest(request.target) as (parent, parts):
                needs_target = any(
                    row.action in _PENDING and row.method is not PlacementMethod.REGISTERED for row in initial.placements
                )
                if parts and needs_target:
                    with _stage_parent(parent, capacity.limits), _descend(parent, parts):
                        pass
                if not parts or needs_target or request.project is not None:
                    lock = self.workspace.mutation(request.target, project=request.project)
        with lock, ExitStack() as stack:
            current, _ = self._plan(request, policy, lookups)
            batch = None
            if self.workspace is not None and request.target.is_dir():
                batch = stack.enter_context(self.workspace.placement_batch(request.target, request.snapshot_id))
            locations = {key: lookup.locations for key, lookup in lookups.items()}
            items = {item.id: item for item in request.inputs.inputs}
            rows = tuple(
                self._execute_normal(request, policy, capacity, items[row.logical_input_id], row, locations, batch)
                for row in current.placements
            )
        return MaterializationResult(rows, all(row.action not in _FAILED for row in rows))

    def _execute_normal(
        self, request: MaterializationRequest, policy: ExecutionPolicy, capacity: _Capacity,
        item: LogicalInput, row: Placement, locations: dict[str, tuple[LocatedContent, ...]],
        batch: PlacementBatch | None,
    ) -> Placement:
        local = tuple(
            location for location in locations.get(item.id, ()) if _valid_location(location, item.content, policy)
        )
        try:
            if row.action is PlacementAction.KEEP:
                identity, location = _verify_existing(request.target, item, local)
                release_cleared = False
                if batch is not None and request.restore_released:
                    # A verified user file may satisfy a restore without conferring ownership.
                    release_cleared = batch.restore_existing(row, identity)
                return replace(row, location=location, release_cleared=release_cleared)
            if row.action not in _PENDING:
                return row
            if row.method is PlacementMethod.REGISTERED:
                choices = _choices(item, local, 0, request, policy)
                return self._use_registered(row, choices)
            destination = request.target / item.path
            with (
                _nearest(destination.parent) as (ancestor, missing),
                _stage_parent(ancestor, capacity.limits) as (approved_stage, approved_path),
                _descend(ancestor, missing) as parent,
            ):
                stage_parent = parent if approved_path is None else approved_stage
                stage_path = approved_path or destination.parent
                private = _private_stage(stage_parent, managed=True) if batch is not None else _private_stage(stage_parent)
                with private as (stage, stage_name), ExitStack() as stack:
                    managed = None
                    if batch is not None:
                        managed = stack.enter_context(batch.track_stage(stage_path / stage_name, stage_parent, stage))
                    choices = _choices(item, local, os.fstat(parent).st_dev, request, policy)
                    result, identity = self._prepare(request, policy, capacity, row, choices, stage, "file", managed)
                    if not _same_directory(destination.parent, parent):
                        raise _fail(ErrorCode.PATH_CONFLICT, "The destination directory changed before publication")
                    if self.workspace is not None:
                        if batch is None:
                            raise _fail(ErrorCode.PATH_CONFLICT, "The Workspace target changed before placement")
                        batch.prepare_placement(result, identity)
                    try:
                        _publish_file(stage, "file", parent, destination.name)
                    except OSError:
                        try:
                            installed = _stat_entry(parent, destination.name)
                        except OSError:
                            capacity.copied += result.additional_bytes
                            raise
                        if installed is not None and (
                            str(installed.st_dev), str(installed.st_ino)
                        ) == (identity.device, identity.inode):
                            capacity.copied += result.additional_bytes
                        raise
                    capacity.copied += result.additional_bytes
                    installed = os.stat(destination.name, dir_fd=parent, follow_symlinks=False)
                    if batch is not None:
                        batch.record_placement(result, FileIdentity.from_stat(installed))
                    return result
        except OperationError as exc:
            action = PlacementAction.CONFLICT if row.action is PlacementAction.KEEP or (
                exc.diagnostic.code is ErrorCode.PATH_CONFLICT
            ) else PlacementAction.UNAVAILABLE
            return _blocked(row, action, exc.diagnostic)
        except OSError as exc:
            diagnostic = _io_diagnostic(exc)
            action = PlacementAction.CONFLICT if diagnostic.code is ErrorCode.PATH_CONFLICT else PlacementAction.UNAVAILABLE
            return _blocked(row, action, diagnostic)
        except ValidationError:
            return _blocked(
                row, PlacementAction.UNAVAILABLE,
                Diagnostic(ErrorCode.RECOVERY_REQUIRED, "The workspace placement record needs recovery"),
            )

    def _use_registered(self, row: Placement, choices: tuple[_Choice, ...]) -> Placement:
        last_error = _fail(ErrorCode.CONTENT_MISSING, "No registered file satisfies the Content pin")
        for choice in choices:
            try:
                _registered(choice, row.content)
                return _selected(row, choice)
            except OSError as exc:
                last_error = OperationError(_io_diagnostic(exc))
            except OperationError as exc:
                last_error = exc
        raise last_error

    def _prepare(
        self, request: MaterializationRequest, policy: ExecutionPolicy, capacity: _Capacity,
        row: Placement, choices: tuple[_Choice, ...], stage: int, name: str,
        managed: PlacementStage | None = None,
    ) -> tuple[Placement, FileIdentity]:
        last_error = _fail(ErrorCode.CONTENT_MISSING, "No local source can be placed on the destination filesystem")
        capacity_blocked = False
        for choice in choices:
            if choice.copies and not capacity.permits(row.content.size):
                capacity_blocked = True
                continue
            try:
                identity = (
                    _stage_choice(choice, row.content, stage, name) if managed is None
                    else _stage_choice(choice, row.content, stage, name, managed)
                )
            except OSError as exc:
                if choice.method is PlacementMethod.REFLINK and exc.errno in _UNSUPPORTED:
                    if request.requested_method is None and not policy.allow_copy:
                        last_error = _fail(ErrorCode.COPY_DISABLED, "Copy-on-write is unavailable and full copies are disabled")
                    else:
                        last_error = _fail(ErrorCode.IO_ERROR, "Copy-on-write is unavailable for the source and destination")
                else:
                    last_error = OperationError(_io_diagnostic(exc))
            except OperationError as exc:
                last_error = exc
            else:
                return _selected(row, choice), identity
            if _stat_entry(stage, name) is not None:
                if managed is None:
                    os.unlink(name, dir_fd=stage)
                elif not managed.discard_file():
                    raise _fail(ErrorCode.PATH_CONFLICT, "A foreign file occupies the placement stage")
        if capacity_blocked:
            raise _fail(ErrorCode.BUDGET_EXCEEDED, "A required full copy exceeds the approved placement capacity")
        raise last_error

    def _materialize_exact(
        self, request: MaterializationRequest, policy: ExecutionPolicy, capacity: _Capacity,
        layout: dict[str, tuple[str, ...]],
    ) -> MaterializationResult:
        _, lookups = self._plan(request, policy)
        with _nearest(request.target.parent) as (anchor, missing):
            # The lock inode remains stable when the assembled directory is published.
            anchor_path = request.target.parents[len(missing)]
            with project_lock(anchor_path):
                if not _same_directory(anchor_path, anchor):
                    raise _fail(ErrorCode.PATH_CONFLICT, "The exact placement parent changed")
                current, _ = self._plan(request, policy, lookups)
                locations = {key: lookup.locations for key, lookup in lookups.items()}
                if any(row.action in _FAILED for row in current.placements):
                    return MaterializationResult(_unpublished(current.placements), False)
                return self._finish_exact(request, policy, capacity, layout, current, locations, anchor, missing)

    def _finish_exact(
        self, request: MaterializationRequest, policy: ExecutionPolicy, capacity: _Capacity,
        layout: dict[str, tuple[str, ...]], current: MaterializationPlan,
        locations: dict[str, tuple[LocatedContent, ...]], anchor: int, missing: tuple[str, ...],
    ) -> MaterializationResult:
        items = {item.id: item for item in request.inputs.inputs}
        if all(row.action is PlacementAction.KEEP for row in current.placements):
            return self._verify_exact(request, policy, layout, current, locations, items)
        if any(row.action is not PlacementAction.INSTALL for row in current.placements):
            raise _fail(ErrorCode.PATH_CONFLICT, "Exact placement cannot extend an occupied target")
        existing = None if missing else _stat_entry(anchor, request.target.name)
        if existing is not None:
            empty = os.open(request.target.name, _DIR_FLAGS, dir_fd=anchor)
            try:
                if os.listdir(empty):
                    raise _fail(ErrorCode.PATH_CONFLICT, "The exact target is no longer empty")
                existing = os.fstat(empty)
            finally:
                os.close(empty)
        anchor_path = request.target.parents[len(missing)]
        rows: list[Placement] = []
        chain = (*missing, request.target.name) if missing else ()
        name_at_destination = chain[0] if missing else request.target.name
        with (
            _stage_parent(anchor, capacity.limits, exclude=anchor_path / name_at_destination) as (stage_parent, _),
            _private_stage(stage_parent) as (stage, _),
        ):
            payload = "target"
            with _descend(stage, (payload, *chain[1:])) as root:
                if existing is None:
                    os.fchmod(root, 0o700)
                else:
                    _prepare_empty_root(root, existing)
                for row in current.placements:
                    item = items[row.logical_input_id]
                    parts = Path(item.path).parts
                    try:
                        with _descend(root, parts[:-1]) as parent:
                            choices = _choices(
                                item, locations.get(item.id, ()), os.fstat(parent).st_dev, request, policy,
                            )
                            result, _ = self._prepare(request, policy, capacity, row, choices, parent, parts[-1])
                            capacity.copied += result.additional_bytes
                            rows.append(result)
                    except (OperationError, OSError) as exc:
                        diagnostic = exc.diagnostic if isinstance(exc, OperationError) else _io_diagnostic(exc)
                        failed = _blocked(row, PlacementAction.UNAVAILABLE, diagnostic)
                        index = len(rows)
                        return MaterializationResult(
                            _unpublished((*current.placements[:index], failed, *current.placements[index + 1:])),
                            False,
                        )
                _exact_xattr(root, _exact_marker(request, root))
                if existing is not None:
                    _preserve_empty_root(anchor, request.target.name, root, existing)
                os.fsync(root)
            if not _same_directory(anchor_path, anchor):
                raise _fail(ErrorCode.PATH_CONFLICT, "The exact parent directory changed before publication")
            if existing is None:
                _rename_noreplace(stage, payload, anchor, name_at_destination)
            else:
                named = os.stat(name_at_destination, dir_fd=anchor, follow_symlinks=False)
                if not _matches_root(named, existing):
                    raise _fail(ErrorCode.PATH_CONFLICT, "The exact target changed before publication")
                os.rename(payload, name_at_destination, src_dir_fd=stage, dst_dir_fd=anchor)
            os.fsync(anchor)
        return MaterializationResult(tuple(rows), True)

    def _verify_exact(
        self, request: MaterializationRequest, policy: ExecutionPolicy, layout: dict[str, tuple[str, ...]],
        current: MaterializationPlan, locations: dict[str, tuple[LocatedContent, ...]],
        items: dict[str, LogicalInput],
    ) -> MaterializationResult:
        rows: list[Placement] = []
        identities: list[tuple[str, FileIdentity]] = []
        with _nearest(request.target) as (root, missing):
            if missing:
                raise _fail(ErrorCode.APPROVAL_MISMATCH, "An empty exact selection does not authorize creating a target")
            if not _exact_layout(root, layout):
                raise _fail(ErrorCode.PATH_CONFLICT, "The exact target structure changed during verification")
            if current.placements and _exact_xattr(root) != _exact_marker(request, root):
                raise _fail(ErrorCode.PATH_CONFLICT, "The exact target no longer has dedicated placement evidence")
            for row in current.placements:
                item = items[row.logical_input_id]
                try:
                    found = tuple(
                        location for location in locations.get(item.id, ()) if _valid_location(location, item.content, policy)
                    )
                    identity, location = _verify_existing(request.target, item, found)
                except (OperationError, OSError) as exc:
                    diagnostic = exc.diagnostic if isinstance(exc, OperationError) else _io_diagnostic(exc)
                    conflict = _blocked(row, PlacementAction.CONFLICT, diagnostic)
                    index = len(rows)
                    return MaterializationResult(
                        (*current.placements[:index], conflict, *current.placements[index + 1:]), False,
                    )
                rows.append(replace(row, location=location))
                identities.append((item.path, identity))
            if not _same_directory(request.target, root) or not _exact_layout(root, layout):
                raise _fail(ErrorCode.PATH_CONFLICT, "The exact target structure changed during verification")
            for path, identity in identities:
                if FileIdentity.from_stat(os.stat(path, dir_fd=root, follow_symlinks=False)) != identity:
                    raise _fail(ErrorCode.PATH_CONFLICT, "An exact placement changed during verification")
        return MaterializationResult(tuple(rows), True)
