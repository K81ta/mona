"""Environment-specific workspace state and read-only reconstruction."""

from __future__ import annotations

import errno
import hashlib
import os
import re
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from .canonical import (
    ValidationError,
    _atomic_write_at,
    canonicalize,
    fields,
    loads,
    placement_path,
    text,
)
from .models import identifier
from .versions import STATE_SCHEMA

if TYPE_CHECKING:
    from .snapshot import Snapshot

STATE_DIRECTORY = ".mona"
STATE_FILENAME = "workspace.json"
_STATE_FIELDS = {"schema", "snapshot_id", "entries"}
_ENTRY_FIELDS = {"input_id", "path", "availability", "verification", "ownership", "released"}
_IDENTITY_FIELDS = {"device", "inode", "size", "mtime_ns", "ctime_ns"}
_SNAPSHOT_ID = re.compile(r"snapshot:sha256:[0-9a-f]{64}")
_UNSIGNED_DECIMAL = re.compile(r"0|[1-9][0-9]*")
_SIGNED_DECIMAL = re.compile(r"0|-?[1-9][0-9]*")


class Availability(StrEnum):
    AVAILABLE = "available"
    MISSING = "missing"
    CONFLICT = "conflict"
    UNKNOWN = "unknown"


class Verification(StrEnum):
    VERIFIED = "verified"
    MISMATCH = "mismatch"
    NOT_CHECKED = "not_checked"
    UNKNOWN = "unknown"


class Ownership(StrEnum):
    UNKNOWN = "unknown"
    USER = "user"
    MONA = "mona"


class PlacementMethod(StrEnum):
    EXISTING = "existing"
    COPY = "copy"
    REFLINK = "reflink"
    HARDLINK = "hardlink"
    SYMLINK = "symlink"
    REGISTERED = "registered"


@dataclass(frozen=True, slots=True)
class FileIdentity:
    """Stat fingerprint for fast observations. It does not authorize deletion."""

    device: str
    inode: str
    size: str
    mtime_ns: str
    ctime_ns: str

    def __post_init__(self) -> None:
        for name in _IDENTITY_FIELDS:
            pattern = _SIGNED_DECIMAL if name in {"mtime_ns", "ctime_ns"} else _UNSIGNED_DECIMAL
            if pattern.fullmatch(text(getattr(self, name))) is None:
                raise ValidationError("File identity fields must use canonical decimal strings")

    @classmethod
    def from_stat(cls, info: os.stat_result) -> FileIdentity:
        return cls(
            str(info.st_dev), str(info.st_ino), str(info.st_size),
            str(info.st_mtime_ns), str(info.st_ctime_ns),
        )

    def to_json(self) -> dict[str, str]:
        return {name: getattr(self, name) for name in _IDENTITY_FIELDS}


@dataclass(frozen=True, slots=True)
class WorkspaceEntry:
    input_id: str
    path: str
    availability: Availability
    verification: Verification
    ownership: Ownership = Ownership.UNKNOWN
    placement: PlacementMethod | None = None
    released: bool = False
    file_identity: FileIdentity | None = None

    def __post_init__(self) -> None:
        identifier(self.input_id)
        placement_path(self.path)
        if not isinstance(self.availability, Availability) or not isinstance(self.verification, Verification):
            raise ValidationError("Unknown workspace availability or verification state")
        if not isinstance(self.ownership, Ownership) or not (
            self.placement is None or isinstance(self.placement, PlacementMethod)
        ):
            raise ValidationError("Unknown workspace ownership or placement method")
        if type(self.released) is not bool:
            raise ValidationError("Workspace release flag must be boolean")
        if self.released and (
            self.placement is not None or self.ownership is Ownership.MONA or self.file_identity is not None
        ):
            raise ValidationError("A released entry cannot retain a managed placement or fingerprint")
        if self.verification is Verification.VERIFIED and self.availability is not Availability.AVAILABLE:
            raise ValidationError("Only an available entry can be verified")
        if self.file_identity is not None and not isinstance(self.file_identity, FileIdentity):
            raise ValidationError("Invalid workspace file identity")

    def to_json(self) -> dict[str, object]:
        result = {
            "input_id": self.input_id,
            "path": self.path,
            "availability": self.availability.value,
            "verification": self.verification.value,
            "ownership": self.ownership.value,
            "released": self.released,
        }
        if self.placement is not None:
            result["placement"] = self.placement.value
        if self.file_identity is not None:
            result["file_identity"] = self.file_identity.to_json()
        return result

    @classmethod
    def from_json(cls, value: object) -> WorkspaceEntry:
        row = fields(value, _ENTRY_FIELDS, {"placement", "file_identity"})
        try:
            availability = Availability(row["availability"])
            verification = Verification(row["verification"])
            ownership = Ownership(row["ownership"])
            placement = PlacementMethod(row["placement"]) if "placement" in row else None
        except ValueError as exc:
            raise ValidationError("Unknown workspace availability, verification, ownership or placement") from exc
        identity = None
        if "file_identity" in row:
            file_fields = fields(row["file_identity"], _IDENTITY_FIELDS)
            identity = FileIdentity(**{key: text(value) for key, value in file_fields.items()})
        return cls(
            text(row["input_id"]), text(row["path"]), availability, verification,
            ownership, placement, row["released"], identity,
        )


@dataclass(frozen=True, slots=True)
class WorkspaceState:
    """Machine-local observations and policy for a particular snapshot."""

    snapshot_id: str | None = None
    entries: tuple[WorkspaceEntry, ...] = ()

    def __post_init__(self) -> None:
        if self.snapshot_id is not None and _SNAPSHOT_ID.fullmatch(text(self.snapshot_id)) is None:
            raise ValidationError("Invalid workspace Snapshot ID")
        if any(not isinstance(entry, WorkspaceEntry) for entry in self.entries):
            raise ValidationError("Invalid workspace state entry")
        entries = tuple(sorted(self.entries, key=lambda entry: entry.input_id))
        if len({entry.input_id for entry in entries}) != len(entries):
            raise ValidationError("Duplicate workspace Logical Input ID")
        if len({entry.path for entry in entries}) != len(entries):
            raise ValidationError("Duplicate workspace destination path")
        object.__setattr__(self, "entries", entries)

    def to_json(self) -> dict[str, object]:
        return {
            "schema": STATE_SCHEMA,
            "snapshot_id": self.snapshot_id,
            "entries": [entry.to_json() for entry in self.entries],
        }

    @classmethod
    def from_json(cls, value: object) -> WorkspaceState:
        row = fields(value, _STATE_FIELDS)
        if row["schema"] != STATE_SCHEMA:
            raise ValidationError("Unsupported workspace state schema")
        if not isinstance(row["entries"], list):
            raise ValidationError("Workspace entries must be an array")
        return cls(row["snapshot_id"], tuple(WorkspaceEntry.from_json(item) for item in row["entries"]))


@dataclass(frozen=True, slots=True)
class _FileObservation:
    availability: Availability
    verification: Verification
    size: int | None = None
    sha256: str | None = None


@contextmanager
def _directory(path: Path | str, *, parent: int | None = None):
    if os.name != "posix" or not hasattr(os, "O_NOFOLLOW"):
        raise NotImplementedError("Safe workspace access requires POSIX no-follow directory descriptors")
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _parent_directory(root: int, path: str):
    parts = path.split("/")
    fd = root
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            if fd != root:
                os.close(fd)
            fd = child
        yield fd, parts[-1]
    finally:
        if fd != root:
            os.close(fd)


@contextmanager
def _open_regular(parent: int, name: str):
    initial = _stat_regular(parent, name)
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise OSError(errno.EINVAL, "Expected a regular file")
        if not os.path.samestat(initial, opened):
            raise OSError(errno.EAGAIN, "File changed during inspection")
        with os.fdopen(fd, "rb", closefd=False) as file:
            yield file, opened
    finally:
        os.close(fd)


def _stat_regular(parent: int, name: str) -> os.stat_result:
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode):
        raise OSError(errno.EINVAL, "Expected a regular file")
    return info


def _unchanged(parent: int, name: str, fd: int, expected: os.stat_result) -> bool:
    original = FileIdentity.from_stat(expected)
    current = FileIdentity.from_stat(os.fstat(fd))
    try:
        named = FileIdentity.from_stat(_stat_regular(parent, name))
    except FileNotFoundError:
        return False
    return original == current == named


def _still_at_path(root: int, path: str, expected: os.stat_result) -> bool:
    try:
        with _parent_directory(root, path) as (parent, name):
            info = _stat_regular(parent, name)
    except OSError:
        return False
    return FileIdentity.from_stat(info) == FileIdentity.from_stat(expected)


def _read_metadata(parent: int, name: str) -> bytes | None:
    try:
        with _open_regular(parent, name) as (file, info):
            data = file.read()
            if not _unchanged(parent, name, file.fileno(), info):
                raise ValidationError("Metadata changed while reading")
            return data
    except FileNotFoundError:
        return None


def _inspect_file(
    root: int, path: str, expected_size: int | None, expected_sha256: str | None, *, verify: bool,
) -> _FileObservation:
    try:
        with _parent_directory(root, path) as (parent, name):
            stat_info = _stat_regular(parent, name)
            if expected_size is not None and stat_info.st_size != expected_size:
                return _FileObservation(Availability.AVAILABLE, Verification.MISMATCH, stat_info.st_size)
            if not verify or expected_sha256 is None:
                return _FileObservation(Availability.AVAILABLE, Verification.NOT_CHECKED, stat_info.st_size)
            with _open_regular(parent, name) as (file, opened):
                hasher = hashlib.sha256()
                size = 0
                if opened.st_size != expected_size:
                    return _FileObservation(Availability.AVAILABLE, Verification.MISMATCH, opened.st_size)
                while block := file.read(1024 * 1024):
                    hasher.update(block)
                    size += len(block)
                    if size > opened.st_size:
                        break
                if (
                    not _unchanged(parent, name, file.fileno(), opened)
                    or not _still_at_path(root, path, opened)
                ):
                    return _FileObservation(Availability.UNKNOWN, Verification.UNKNOWN)
                sha256 = hasher.hexdigest()
                matched = size == expected_size and sha256 == expected_sha256
                verification = Verification.VERIFIED if matched else Verification.MISMATCH
                return _FileObservation(Availability.AVAILABLE, verification, size, sha256)
    except FileNotFoundError:
        return _FileObservation(Availability.MISSING, Verification.NOT_CHECKED)
    except OSError as exc:
        if exc.errno in {errno.EINVAL, errno.ELOOP, errno.ENOTDIR}:
            return _FileObservation(Availability.CONFLICT, Verification.UNKNOWN)
        return _FileObservation(Availability.UNKNOWN, Verification.UNKNOWN)


def read_state(root: Path) -> WorkspaceState | None:
    """Read local workspace state. Return None if the state has not been created."""
    with _directory(root) as project:
        try:
            with _directory(STATE_DIRECTORY, parent=project) as directory:
                data = _read_metadata(directory, STATE_FILENAME)
        except FileNotFoundError:
            return None
    return WorkspaceState.from_json(loads(data)) if data is not None else None


def write_state(root: Path, state: WorkspaceState, *, overwrite: bool = False) -> None:
    """Write state within .mona without following links or replacing user data."""
    data = canonicalize(state.to_json()) + b"\n"
    with _directory(root) as project:
        try:
            os.mkdir(STATE_DIRECTORY, 0o700, dir_fd=project)
            os.fsync(project)
        except FileExistsError:
            pass
        with _directory(STATE_DIRECTORY, parent=project) as directory:
            try:
                _stat_regular(directory, STATE_FILENAME)
            except FileNotFoundError:
                pass
            _atomic_write_at(directory, STATE_FILENAME, data, overwrite=overwrite)


def rebuild_state(root: Path, snapshot: Snapshot, *, verify: bool = False) -> WorkspaceState:
    """Inspect only the snapshot's paths. Recovered files have unknown ownership."""
    entries = []
    with _directory(root) as project:
        for item in snapshot.inputs:
            path = placement_path(item.path)
            observation = _inspect_file(project, path, item.content.size, item.content.sha256, verify=verify)
            placement = PlacementMethod.EXISTING if observation.availability is Availability.AVAILABLE else None
            entries.append(WorkspaceEntry(item.id, path, observation.availability, observation.verification,
                                          placement=placement))
    return WorkspaceState(snapshot.snapshot_id, tuple(entries))
