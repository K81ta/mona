"""Read Git refs and Git objects without executing Git or following repository configuration."""

from __future__ import annotations

import hashlib
import os
import re
import stat
import struct
import zlib
from bisect import bisect_left
from collections import defaultdict, deque
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from mona.core.canonical import ValidationError

MAX_OBJECT_SIZE = 32 * 1024 * 1024
MAX_PACK_SIZE = 128 * 1024 * 1024
_MAX_INDEX_SIZE = 128 * 1024 * 1024
_MAX_METADATA_SIZE = 4 * 1024 * 1024
_MAX_REMOTE_OBJECTS = 100_000
_MAX_DELTA_DEPTH = 64
_READ_CHUNK = 16 * 1024
_DIRECTORY_FLAGS = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_TYPES = {1: "commit", 2: "tree", 3: "blob", 4: "tag"}
_OBJECT_ID = re.compile(r"[0-9a-f]+")
_PACK_INDEX = re.compile(r"pack-(?:[0-9a-f]{40}|[0-9a-f]{64})\.idx")
_REF = re.compile(r"refs/(?:heads|tags)/[A-Za-z0-9_][A-Za-z0-9_./-]*")
_HEADER = re.compile(rb"(commit|tree|blob|tag) (0|[1-9][0-9]*)")
_HASH_LENGTH = {"sha1": 20, "sha256": 32}


def _invalid(message: str = "Invalid Git object data") -> ValidationError:
    return ValidationError(message)


def _exact(stream: BinaryIO, size: int) -> bytes:
    data = stream.read(size)
    if len(data) != size:
        raise _invalid("Truncated Git object data")
    return data


def _u32(data: bytes, start: int) -> int:
    return struct.unpack_from(">I", data, start)[0]


def _hash(object_format: str, data: bytes = b""):
    return hashlib.new(object_format, data, usedforsecurity=False)


def _identifier(object_format: str, kind: str, contents: bytes) -> str:
    digest = _hash(object_format, f"{kind} {len(contents)}\0".encode("ascii"))
    digest.update(contents)
    return digest.hexdigest()


def _size(stream: BinaryIO, limit: int, end: int | None = None) -> bytes:
    """Inflate one zlib stream with an explicit output cap and rewind trailing input."""
    result = bytearray()
    inflater = zlib.decompressobj()
    compressed_at = stream.tell()
    limit_at = compressed_at + MAX_PACK_SIZE
    if end is not None:
        limit_at = min(limit_at, end)
    while not inflater.eof:
        available = min(_READ_CHUNK, limit_at - stream.tell())
        if available <= 0 or not (data := stream.read(available)):
            raise _invalid("Truncated Git object compression stream")
        try:
            result.extend(inflater.decompress(data, limit - len(result) + 1))
        except zlib.error:
            raise _invalid("Invalid Git object compression stream") from None
        if len(result) > limit:
            raise _invalid("Git object exceeds its declared or permitted size")
    if inflater.unused_data:
        stream.seek(-len(inflater.unused_data), os.SEEK_CUR)
    return bytes(result)


@contextmanager
def _directory(root: Path, parts: tuple[str, ...] = ()):
    descriptor = os.open(root, _DIRECTORY_FLAGS)
    try:
        for part in parts:
            child = os.open(part, _DIRECTORY_FLAGS, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        yield descriptor
    finally:
        os.close(descriptor)


@contextmanager
def _file(root: Path, parts: tuple[str, ...]):
    try:
        with _directory(root, parts[:-1]) as parent:
            descriptor = os.open(parts[-1], _FILE_FLAGS, dir_fd=parent)
    except FileNotFoundError:
        raise
    except OSError:
        raise _invalid("Git metadata path is not safely accessible") from None
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise _invalid("Git metadata is not a regular file")
        yield stream


def _metadata(root: Path, *parts: str, limit: int = _MAX_METADATA_SIZE) -> bytes | None:
    try:
        with _file(root, parts) as stream:
            data = stream.read(limit + 1)
    except FileNotFoundError:
        return None
    if len(data) > limit:
        raise _invalid("Git metadata exceeds the permitted size")
    return data


def _ascii(value: bytes) -> str:
    try:
        return value.decode("ascii")
    except UnicodeDecodeError:
        raise _invalid("Invalid text in Git metadata") from None


def _safe_ref(name: str) -> bool:
    return (
        name == "HEAD" or bool(_REF.fullmatch(name))
        and "//" not in name and ".." not in name
        and not name.endswith(("/", "."))
        and not any(part.endswith(".lock") for part in name.split("/"))
    )


def _configured_format(config: bytes | None) -> str:
    """Read only extensions.objectFormat. Includes and other options are inert."""
    section = b""
    primary = "sha1"
    for line in (config or b"").splitlines():
        line = line.strip()
        if line.startswith(b"["):
            section = line.partition(b"]")[0].removeprefix(b"[").lower()
            continue
        key, _, raw = line.partition(b"=")
        if section == b"extensions" and key.strip().lower() == b"objectformat":
            value = re.split(rb"[#;]", raw, maxsplit=1)[0].strip()
            primary = _ascii(value.strip(b'"')).lower()
        if section == b"extensions" and key.strip().lower() == b"refstorage":
            value = re.split(rb"[#;]", raw, maxsplit=1)[0].strip().strip(b'"').lower()
            if value != b"files":
                raise _invalid("Unsupported Git reference storage format")
    if primary not in _HASH_LENGTH:
        raise _invalid("Unsupported Git object format")
    return primary


def _real_directory(path: Path) -> Path:
    try:
        return path.resolve(strict=True)
    except FileNotFoundError:
        raise
    except (OSError, RuntimeError):
        raise _invalid("Git repository directory is not accessible") from None


def _git_dirs(path: Path) -> tuple[Path, Path]:
    root = _real_directory(path)
    if not root.is_dir():
        raise _invalid("Git repository path must identify a directory")
    dotgit = root / ".git"
    if dotgit.is_symlink():
        raise _invalid("A Git metadata directory cannot be a symbolic link")
    if dotgit.is_dir():
        return dotgit, dotgit
    pointer = _metadata(root, ".git")
    if pointer is None:
        return root, root
    prefix = b"gitdir: "
    if not pointer.startswith(prefix) or b"\0" in pointer:
        raise _invalid("Invalid Git worktree directory pointer")
    pointed = root / os.fsdecode(pointer.removeprefix(prefix).rstrip(b"\r\n"))
    if pointed.parent.name != "worktrees":
        raise _invalid("Git worktree metadata falls outside its common repository")
    git_dir = _real_directory(pointed)
    common = git_dir.parent.parent
    if (
        git_dir.parent.name != "worktrees"
        or _metadata(git_dir, "commondir") not in {b"../..", b"../..\n", b"../..\r\n"}
    ):
        raise _invalid("Git worktree metadata falls outside its common repository")
    backlink = _metadata(git_dir, "gitdir")
    if backlink is None or b"\0" in backlink or _real_directory(git_dir / os.fsdecode(backlink.rstrip(b"\r\n"))) != dotgit:
        raise _invalid("Git worktree directory does not match its linked metadata")
    return git_dir, common


@dataclass(frozen=True, slots=True)
class _Index:
    data: bytes
    checksum: bytes
    width: int
    count: int
    fanout: tuple[int, ...]
    names_at: int
    offsets_at: int
    offset_stride: int
    object_stride: int
    large_count: int = 0

    def object_at(self, position: int) -> bytes:
        start = self.names_at + position * self.object_stride
        return self.data[start:start + self.width]

    def lookup(self, name: bytes) -> int | None:
        low = self.fanout[name[0] - 1] if name[0] else 0
        high = self.fanout[name[0]]
        found = bisect_left(range(self.count), name, low, high, key=self.object_at)
        if found == high or self.object_at(found) != name:
            return None
        offset = _u32(self.data, self.offsets_at + found * self.offset_stride)
        if self.offset_stride == 4 and offset & 0x80000000:
            position = offset & 0x7fffffff
            if position >= self.large_count:
                raise _invalid("Invalid Git pack large offset")
            return struct.unpack_from(">Q", self.data, self.offsets_at + self.count * 4 + position * 8)[0]
        return offset


def _index(data: bytes, object_format: str) -> _Index:
    width = _HASH_LENGTH[object_format]
    version_2 = data.startswith(b"\xfftOc")
    fanout_at = 8 if version_2 else 0
    if len(data) < fanout_at + 1024 + 2 * width:
        raise _invalid("Truncated Git pack index")
    if version_2 and _u32(data, 4) != 2:
        raise _invalid("Unsupported Git pack index version")
    if not version_2 and width != 20:
        raise _invalid("Unsupported Git pack index for this object format")
    if _hash(object_format, data[:-width]).digest() != data[-width:]:
        raise _invalid("Git pack index checksum mismatch")
    fanout = struct.unpack_from(">256I", data, fanout_at)
    if tuple(sorted(fanout)) != fanout:
        raise _invalid("Invalid Git pack index fanout")
    start = fanout_at + 1024
    count = fanout[-1]
    if version_2:
        offsets_at = start + count * (width + 4)
        end = offsets_at + count * 4
        remaining = len(data) - end - 2 * width
        if remaining < 0 or remaining % 8:
            raise _invalid("Invalid Git pack index length")
        return _Index(data, data[-2 * width:-width], width, count, fanout, start, offsets_at, 4, width, remaining // 8)
    if len(data) != start + count * (4 + width) + 2 * width:
        raise _invalid("Invalid Git pack index length")
    return _Index(data, data[-2 * width:-width], width, count, fanout, start + 4, start, width + 4, width + 4)


@dataclass(frozen=True, slots=True)
class _Packed:
    kind: str | None
    body: bytes
    offset_base: int | None = None
    oid_base: str | None = None


def _packed(
    stream: BinaryIO, offset: int, width: int, end: int, *,
    allowed: frozenset[str] | None = None, budget: _Expansion | None = None,
) -> _Packed:
    if not 12 <= offset < end:
        raise _invalid("Invalid Git pack object offset")
    stream.seek(offset)

    def byte() -> int:
        if stream.tell() >= end:
            raise _invalid("Truncated Git pack object header")
        return _exact(stream, 1)[0]

    part = byte()
    code = (part >> 4) & 7
    size = part & 15
    shift = 4
    while part & 128:
        if shift > 60:
            raise _invalid("Git pack object length is out of range")
        part = byte()
        size |= (part & 127) << shift
        shift += 7
    if size > MAX_OBJECT_SIZE:
        raise _invalid("Git object exceeds the permitted size")

    kind = _TYPES.get(code)
    if kind is not None and allowed is not None and kind not in allowed:
        raise _invalid("Git pack contains an unrequested object type")
    offset_base = None
    oid_base = None
    if code == 6:
        part = byte()
        distance = part & 127
        while part & 128:
            if distance >= offset:
                raise _invalid("Invalid Git pack delta distance")
            part = byte()
            distance = ((distance + 1) << 7) | (part & 127)
        offset_base = offset - distance
        if not 12 <= offset_base < offset:
            raise _invalid("Invalid Git pack delta offset")
    elif code == 7:
        if end - stream.tell() < width:
            raise _invalid("Truncated Git pack delta identifier")
        oid_base = _exact(stream, width).hex()
    elif kind is None:
        raise _invalid("Unknown Git pack object type")
    if budget is not None:
        budget.reserve(size)
    body = _size(stream, size, end)
    if len(body) != size:
        raise _invalid("Git pack object length mismatch")
    return _Packed(kind, body, offset_base, oid_base)


def _pack_header(stream: BinaryIO, width: int) -> tuple[int, int, bytes]:
    try:
        stream.seek(0, os.SEEK_END)
        end = stream.tell() - width
        if end < 12:
            raise _invalid("Truncated Git pack")
        stream.seek(end)
        trailer = _exact(stream, width)
        stream.seek(0)
        magic, version, count = struct.unpack(">4sII", _exact(stream, 12))
    except OSError:
        raise _invalid("Git pack requires a seekable stream") from None
    if magic != b"PACK" or version not in {2, 3}:
        raise _invalid("Unsupported Git pack header")
    return count, end, trailer


@dataclass(slots=True)
class _Expansion:
    used: int = 0

    def reserve(self, size: int) -> None:
        if size > MAX_PACK_SIZE - self.used:
            raise _invalid("Git objects exceed the permitted total expansion")
        self.used += size


def _apply_delta(base: bytes, instructions: bytes, *, budget: _Expansion | None = None) -> bytes:
    cursor = 0
    base_view = memoryview(base)

    def byte() -> int:
        nonlocal cursor
        if cursor >= len(instructions):
            raise _invalid("Truncated Git delta instruction")
        result = instructions[cursor]
        cursor += 1
        return result

    def quantity() -> int:
        value = 0
        for shift in range(0, 64, 7):
            item = byte()
            value |= (item & 127) << shift
            if not item & 128:
                return value
        raise _invalid("Git delta quantity is out of range")

    if quantity() != len(base):
        raise _invalid("Git delta base length mismatch")
    size = quantity()
    if size > MAX_OBJECT_SIZE:
        raise _invalid("Git delta exceeds the permitted size")
    if budget is not None:
        budget.reserve(size)
    result = bytearray()
    while cursor < len(instructions):
        command = byte()
        if command & 128:
            offset = sum(byte() << (index * 8) for index in range(4) if command & (1 << index))
            length = sum(byte() << (index * 8) for index in range(3) if command & (16 << index)) or 65536
            if offset + length > len(base) or len(result) + length > size:
                raise _invalid("Git delta copy exceeds its base or result size")
            result.extend(base_view[offset:offset + length])
        else:
            if command == 0 or cursor + command > len(instructions) or len(result) + command > size:
                raise _invalid("Invalid Git delta insertion")
            result.extend(instructions[cursor:cursor + command])
            cursor += command
    if len(result) != size:
        raise _invalid("Git delta result length mismatch")
    return bytes(result)


class GitObjectReader:
    """Read verified SHA-1/SHA-256 objects from an explicit Git object database."""

    def __init__(self, repository: Path) -> None:
        self._git_dir, self._common_dir = _git_dirs(repository)
        self.object_format = _configured_format(_metadata(self._common_dir, "config"))
        self._width = _HASH_LENGTH[self.object_format]
        self._indices: tuple[tuple[str, _Index], ...] | None = None
        self._remote: dict[str, tuple[str, bytes]] = {}
        self._remote_bytes = 0

    @classmethod
    def empty(cls, object_format: str) -> GitObjectReader:
        """Create an isolated in-memory database for verified remote packs."""
        if object_format not in _HASH_LENGTH:
            raise _invalid("Unsupported Git object format")
        self = cls.__new__(cls)
        self._git_dir = self._common_dir = None
        self.object_format = object_format
        self._width = _HASH_LENGTH[object_format]
        self._indices = ()
        self._remote = {}
        self._remote_bytes = 0
        return self

    def _validate_oid(self, oid: str) -> None:
        if not isinstance(oid, str) or len(oid) != self._width * 2 or not _OBJECT_ID.fullmatch(oid):
            raise _invalid("Invalid Git object identifier for this repository")

    def _packed_ref(self, name: str) -> str | None:
        if self._common_dir is None:
            return None
        data = _metadata(self._common_dir, "packed-refs")
        if data is None:
            return None
        found = None
        for line in data.splitlines():
            if line.startswith((b"#", b"^")):
                continue
            raw_oid, _, raw_name = line.partition(b" ")
            if raw_name == name.encode("ascii"):
                if found is not None:
                    raise _invalid("Duplicate Git packed reference")
                found = _ascii(raw_oid)
                self._validate_oid(found)
        return found

    def resolve_ref(self, ref: str) -> str | None:
        """Read HEAD or a fully qualified branch/tag and dereference symbolic refs."""
        if not isinstance(ref, str) or not _safe_ref(ref):
            raise _invalid("Invalid Git branch or tag reference")
        seen: set[str] = set()
        while ref not in seen and len(seen) < 16:
            seen.add(ref)
            directory = self._git_dir if ref == "HEAD" else self._common_dir
            if directory is None:
                return None
            raw = _metadata(directory, *ref.split("/"), limit=4096)
            if raw is None:
                return self._packed_ref(ref) if ref != "HEAD" else None
            value = _ascii(raw.rstrip(b"\r\n"))
            if value.startswith("ref: "):
                ref = value.removeprefix("ref: ")
                if not _safe_ref(ref):
                    raise _invalid("Invalid Git symbolic reference")
                continue
            self._validate_oid(value)
            return value
        raise _invalid("Cyclic or excessively deep Git symbolic reference")

    def _pack_indices(self) -> tuple[tuple[str, _Index], ...]:
        if self._indices is not None:
            return self._indices
        try:
            with _directory(self._common_dir, ("objects", "pack")) as directory:
                names = sorted(name for name in os.listdir(directory) if _PACK_INDEX.fullmatch(name))
        except FileNotFoundError:
            names = ()
        except OSError:
            raise _invalid("Git pack directory is not safely accessible") from None
        indices = []
        for name in names:
            data = _metadata(self._common_dir, "objects", "pack", name, limit=_MAX_INDEX_SIZE)
            if data is not None:
                indices.append((name.removesuffix(".idx") + ".pack", _index(data, self.object_format)))
        self._indices = tuple(indices)
        return self._indices

    def _read_loose(self, oid: str, budget: _Expansion) -> tuple[str, bytes] | None:
        try:
            with _file(self._common_dir, ("objects", oid[:2], oid[2:])) as stream:
                data = _size(stream, min(MAX_OBJECT_SIZE, MAX_PACK_SIZE - budget.used) + 64)
                if stream.read(1):
                    raise _invalid("Trailing data after a Git loose object")
        except FileNotFoundError:
            return None
        header, separator, contents = data.partition(b"\0")
        match = _HEADER.fullmatch(header) if separator and len(header) <= 64 else None
        if match is None or int(match[2]) != len(contents) or len(contents) > MAX_OBJECT_SIZE:
            raise _invalid("Invalid Git loose object header or size")
        budget.reserve(len(contents))
        return _ascii(match[1]), contents

    def _read_local(
        self, oid: str, seen: frozenset, budget: _Expansion, *, depth: int,
    ) -> tuple[str, bytes]:
        if depth > _MAX_DELTA_DEPTH or oid in seen:
            raise _invalid("Cyclic or excessively deep Git delta chain")
        if result := self._read_loose(oid, budget):
            return self._verified(oid, result)
        key = bytes.fromhex(oid)
        for name, index in self._pack_indices():
            if (offset := index.lookup(key)) is None:
                continue
            try:
                with _file(self._common_dir, ("objects", "pack", name)) as stream:
                    count, end, trailer = _pack_header(stream, self._width)
                    if count != index.count or trailer != index.checksum:
                        raise _invalid("Git pack differs from its index")
                    result = self._read_offset(stream, name, offset, end, seen | {oid}, budget, depth=depth)
            except FileNotFoundError:
                raise _invalid("Git pack index has no corresponding pack") from None
            return self._verified(oid, result)
        raise KeyError(oid)

    def _read_offset(
        self, stream: BinaryIO, name: str, offset: int, end: int, seen: frozenset, budget: _Expansion, *, depth: int,
    ) -> tuple[str, bytes]:
        address = (name, offset)
        if depth > _MAX_DELTA_DEPTH or address in seen:
            raise _invalid("Cyclic or excessively deep Git delta chain")
        row = _packed(stream, offset, self._width, end, budget=budget)
        if row.kind is not None:
            return row.kind, row.body
        seen |= {address}
        if row.offset_base is not None:
            kind, base = self._read_offset(stream, name, row.offset_base, end, seen, budget, depth=depth + 1)
        else:
            try:
                kind, base = self._read_local(row.oid_base, seen, budget, depth=depth + 1)
            except KeyError:
                raise _invalid("Git pack delta base is missing") from None
        return kind, _apply_delta(base, row.body, budget=budget)

    def _verified(self, oid: str, record: tuple[str, bytes]) -> tuple[str, bytes]:
        kind, contents = record
        if _identifier(self.object_format, kind, contents) != oid:
            raise _invalid("Git object does not match its object identifier")
        return record

    def read(self, oid: str) -> tuple[str, bytes]:
        """Read one object and verify its type, size and Git object hash."""
        self._validate_oid(oid)
        if oid in self._remote:
            return self._remote[oid]
        if self._common_dir is None:
            raise KeyError(oid)
        return self._read_local(oid, frozenset(), _Expansion(), depth=0)

    def add_pack(self, pack: BinaryIO, *, allowed_types: frozenset[str], wanted: str) -> None:
        """Verify and atomically admit a filtered network response for one request."""
        self._validate_oid(wanted)
        if allowed_types not in {frozenset({"commit", "tree"}), frozenset({"blob"})}:
            raise _invalid("Unsupported Git pack admission scope")
        count, end, trailer = _pack_header(pack, self._width)
        if not count or count > _MAX_REMOTE_OBJECTS or end + self._width > MAX_PACK_SIZE:
            raise _invalid("Git pack exceeds permitted bounds")
        if allowed_types == {"blob"} and count != 1:
            raise _invalid("Git pack contains unrequested blobs")
        pack.seek(0)
        hashed = _hash(self.object_format)
        while pack.tell() < end:
            hashed.update(_exact(pack, min(_READ_CHUNK, end - pack.tell())))
        if hashed.digest() != trailer:
            raise _invalid("Git pack checksum mismatch")
        admitted = self._filtered_pack(pack, count, end, allowed_types, wanted)
        total = self._remote_bytes + sum(len(data) for oid, (_, data) in admitted.items() if oid not in self._remote)
        if total > MAX_PACK_SIZE:
            raise _invalid("Git objects exceed the permitted total size")
        self._remote.update(admitted)
        self._remote_bytes = total

    def _filtered_pack(
        self, pack: BinaryIO, count: int, end: int, allowed: frozenset[str], wanted: str,
    ) -> dict[str, tuple[str, bytes]]:
        offset = 12
        budget = _Expansion()
        ready: deque[tuple[int, str, bytes, int]] = deque()
        offsets: dict[int, list[tuple[int, bytes]]] = defaultdict(list)
        oids: dict[str, list[tuple[int, bytes]]] = defaultdict(list)
        for _ in range(count):
            row = _packed(pack, offset, self._width, end, allowed=allowed, budget=budget)
            if row.kind is not None:
                ready.append((offset, row.kind, row.body, 0))
            elif row.offset_base is not None:
                offsets[row.offset_base].append((offset, row.body))
            else:
                oids[row.oid_base].append((offset, row.body))
            offset = pack.tell()
        if offset != end:
            raise _invalid("Git pack object count disagrees with its contents")

        def expand(
            dependencies: list[tuple[int, bytes]], kind: str, contents: bytes, depth: int,
        ) -> None:
            if dependencies and depth >= _MAX_DELTA_DEPTH:
                raise _invalid("Git delta chain exceeds the permitted depth")
            for position, instructions in dependencies:
                derived = _apply_delta(contents, instructions, budget=budget)
                ready.append((position, kind, derived, depth + 1))

        for oid in tuple(oids.keys() & self._remote.keys()):
            kind, contents = self._remote[oid]
            expand(oids.pop(oid), kind, contents, 0)
        records = {}
        while ready:
            position, kind, contents, depth = ready.popleft()
            oid = _identifier(self.object_format, kind, contents)
            if kind not in allowed or (kind in {"blob", "commit"} and oid != wanted) or oid in records:
                raise _invalid("Git pack contains an unrequested or duplicate object")
            records[oid] = (kind, contents)
            expand(offsets.pop(position, []), kind, contents, depth)
            expand(oids.pop(oid, []), kind, contents, depth)
        if offsets or oids:
            raise _invalid("Git pack delta base is missing or cyclic")
        required = "blob" if allowed == {"blob"} else "commit"
        if wanted not in records or records[wanted][0] != required:
            raise _invalid("Git pack omitted the requested object")
        return records
