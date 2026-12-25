"""Read selected definition blobs from one Git commit without a checkout."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from pathlib import Path
from tempfile import TemporaryFile
from urllib.parse import urlsplit

import httpx

from mona.contracts.common import ExecutionPolicy
from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError
from mona.core.canonical import ValidationError, relative_path, text
from mona.core.models import source_url
from mona.transport import AnonymousHTTPTransport

from .git_objects import MAX_PACK_SIZE, GitObjectReader

_OBJECT_ID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_REF = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]*")
_MAX_PACKET_SIZE = 65520
_MAX_METADATA_BYTES = 4 * 1024**2


def _error(code: ErrorCode, message: str) -> OperationError:
    return OperationError(Diagnostic(code, message))


def _reference_names(revision: str) -> tuple[str, ...]:
    if (
        not _REF.fullmatch(revision) or ".." in revision or "//" in revision
        or revision.endswith(("/", "."))
        or any(part.startswith(".") or part.endswith(".lock") for part in revision.split("/"))
    ):
        raise _error(ErrorCode.INVALID_ARGUMENT, "Invalid Git branch, tag, or commit")
    if revision == "HEAD" or revision.startswith(("refs/heads/", "refs/tags/")):
        return (revision,)
    if revision.startswith("refs/"):
        raise _error(ErrorCode.INVALID_ARGUMENT, "Git reference must name a branch or tag")
    return (f"refs/heads/{revision}", f"refs/tags/{revision}")


def _choose_ref(references: dict[str, str], names: tuple[str, ...]) -> str:
    matched = [name for name in names if name in references]
    if len(matched) > 1:
        raise _error(ErrorCode.SOURCE_AMBIGUOUS, "Both a Git branch and a tag match the supplied name")
    if not matched:
        raise _error(ErrorCode.TARGET_NOT_FOUND, "Git branch or tag was not found")
    return matched[0]


def _line_oid(body: bytes, name: bytes, digits: int) -> str:
    header = body.split(b"\n\n", 1)[0]
    found = [line[len(name) + 1:] for line in header.split(b"\n") if line.startswith(name + b" ")]
    if len(found) != 1 or len(found[0]) != digits or not re.fullmatch(rb"[0-9a-f]+", found[0]):
        raise ValidationError("Invalid Git object header")
    return found[0].decode("ascii")


def _local_commit(git: GitObjectReader, revision: str) -> str:
    pinned = _OBJECT_ID.fullmatch(revision) is not None
    if pinned:
        target = revision
    else:
        names = _reference_names(revision)
        references = {name: oid for name in names if (oid := git.resolve_ref(name)) is not None}
        target = references[_choose_ref(references, names)]
    seen = set()
    while target not in seen and len(seen) < 128:
        seen.add(target)
        kind, body = git.read(target)
        if kind == "commit":
            return target
        if pinned or kind != "tag":
            break
        target = _line_oid(body, b"object", len(target))
    raise _error(ErrorCode.IDENTITY_MISMATCH, "Git reference did not identify the required commit")


def _protocol_error() -> OperationError:
    return _error(ErrorCode.SOURCE_UNAVAILABLE, "Invalid response from the Git definition server")


def _packets(chunks: Iterable[bytes]) -> Iterator[bytes | int]:
    buffer = bytearray()
    length = None
    for chunk in chunks:
        buffer.extend(chunk)
        offset = 0
        while True:
            if length is None:
                if len(buffer) - offset < 4:
                    break
                header = bytes(buffer[offset:offset + 4])
                if not re.fullmatch(rb"[0-9a-f]{4}", header):
                    raise _protocol_error()
                length = int(header, 16)
                offset += 4
                if length in (0, 1, 2):
                    yield length
                    length = None
                    continue
                if not 4 < length <= _MAX_PACKET_SIZE:
                    raise _protocol_error()
                length -= 4
            if len(buffer) - offset < length:
                break
            yield bytes(buffer[offset:offset + length])
            offset += length
            length = None
        del buffer[:offset]
    if buffer or length is not None:
        raise _protocol_error()


def _packet(text: str) -> bytes:
    payload = text.encode("ascii") + b"\n"
    return f"{len(payload) + 4:04x}".encode("ascii") + payload


def _bounded_body(response: httpx.Response, limit: int) -> Iterator[bytes]:
    used = 0
    for chunk in response.iter_raw():
        used += len(chunk)
        if used > limit:
            raise _error(ErrorCode.BUDGET_EXCEEDED, "Git definition response exceeds the byte limit")
        yield chunk


def _metadata_packets(packets: Iterable[bytes | int]) -> Iterator[bytes]:
    for line in packets:
        if line == 0:
            return
        if not isinstance(line, bytes):
            raise _protocol_error()
        yield line
    raise _protocol_error()


class _RemoteGit:
    """Request protocol v2 filters directly so Git cannot retry unfiltered."""

    def __init__(self, client: httpx.Client, repository: str) -> None:
        self.client = client
        self.base = httpx.URL(repository)
        self.headers = {"Git-Protocol": "version=2", "Accept-Encoding": "identity"}
        url = self.base.copy_with(path=f"{self.base.path.rstrip('/')}/info/refs")
        url = url.copy_merge_params({"service": "git-upload-pack"})
        with self.client.stream("GET", url, headers=self.headers) as response:
            self._validate_response(response, "advertisement")
            packets = _packets(_bounded_body(response, _MAX_METADATA_BYTES))
            if next(packets, None) != b"version 2\n":
                raise _error(ErrorCode.SOURCE_UNAVAILABLE, "Git server must support protocol version 2")
            self.capabilities = {}
            for line in _metadata_packets(packets):
                key, _, value = line.rstrip(b"\n").partition(b"=")
                if key in self.capabilities:
                    raise _protocol_error()
                self.capabilities[key] = value
        if b"filter" not in self.capabilities.get(b"fetch", b"").split() or b"ls-refs" not in self.capabilities:
            raise _error(ErrorCode.SOURCE_UNAVAILABLE, "Git server does not support filtered definition retrieval")
        object_format = self.capabilities.get(b"object-format", b"sha1")
        if object_format not in {b"sha1", b"sha256"}:
            raise _protocol_error()
        self.object_format = object_format.decode("ascii")

    @staticmethod
    def _validate_response(response: httpx.Response, suffix: str) -> None:
        response.raise_for_status()
        if response.headers.get("content-type", "").split(";", 1)[0] != f"application/x-git-upload-pack-{suffix}":
            raise _protocol_error()
        if response.headers.get("content-encoding", "identity") != "identity":
            raise _protocol_error()

    def _request(self, command: str, arguments: tuple[str, ...]) -> Iterator[bytes | int]:
        url = self.base.copy_with(path=f"{self.base.path.rstrip('/')}/git-upload-pack")
        headers = {
            **self.headers, "Content-Type": "application/x-git-upload-pack-request",
            "Accept": "application/x-git-upload-pack-result",
        }
        body = _packet(f"command={command}")
        if b"object-format" in self.capabilities:
            body += _packet(f"object-format={self.object_format}")
        body += b"0001" + b"".join(_packet(argument) for argument in arguments) + b"0000"
        self.client.cookies.clear()
        with self.client.stream("POST", url, headers=headers, content=body) as response:
            self._validate_response(response, "result")
            limit = _MAX_METADATA_BYTES if command == "ls-refs" else MAX_PACK_SIZE + _MAX_METADATA_BYTES
            yield from _packets(_bounded_body(response, limit))

    def commit(self, revision: str) -> str:
        if _OBJECT_ID.fullmatch(revision):
            return revision
        names = _reference_names(revision)
        references = {}
        request = self._request("ls-refs", ("peel", *(f"ref-prefix {name}" for name in names)))
        for line in _metadata_packets(request):
            parts = line.decode("utf-8", errors="replace").split()
            if len(parts) >= 2 and parts[1] in names:
                peeled = next((part.removeprefix("peeled:") for part in parts[2:] if part.startswith("peeled:")), None)
                identifier = peeled or parts[0]
                if not _OBJECT_ID.fullmatch(identifier) or parts[1] in references:
                    raise _protocol_error()
                references[parts[1]] = identifier
        return references[_choose_ref(references, names)]

    def fetch(self, git: GitObjectReader, identifier: str, *, commit: bool) -> None:
        arguments = ["no-progress", "ofs-delta", "filter blob:none", f"want {identifier}", "done"]
        if commit:
            if b"shallow" not in self.capabilities[b"fetch"].split():
                raise _error(ErrorCode.SOURCE_UNAVAILABLE, "Git server does not support shallow definition retrieval")
            arguments.insert(0, "deepen 1")
        with TemporaryFile() as pack:
            in_pack = False
            end_pack = False
            for packet in self._request("fetch", tuple(arguments)):
                if packet == b"packfile\n":
                    in_pack = True
                elif packet == 0:
                    end_pack = in_pack
                    break
                elif in_pack:
                    if not isinstance(packet, bytes) or packet[:1] not in (b"\x01", b"\x02"):
                        raise _protocol_error()
                    if packet[:1] == b"\x01":
                        if pack.tell() + len(packet) - 1 > MAX_PACK_SIZE:
                            raise _error(ErrorCode.BUDGET_EXCEEDED, "Filtered Git definition pack exceeds the byte limit")
                        pack.write(packet[1:])
            if not end_pack or not pack.tell():
                raise _protocol_error()
            pack.seek(0)
            allowed = frozenset(("tree", "commit")) if commit else frozenset(("blob",))
            git.add_pack(pack, allowed_types=allowed, wanted=identifier)


def _tree(git: GitObjectReader, object_id: str) -> dict[bytes, tuple[bytes, str]]:
    kind, data = git.read(object_id)
    if kind != "tree":
        raise ValidationError("Git tree reference points to a different object kind")
    entries = {}
    width = len(object_id) // 2
    start = 0
    while start < len(data):
        end = data.find(b"\0", start)
        if end < start or end + 1 + width > len(data):
            raise ValidationError("Invalid Git tree entry")
        mode, separator, name = data[start:end].partition(b" ")
        if not separator or not name or b"/" in name or name in entries:
            raise ValidationError("Invalid Git tree name")
        start = end + 1 + width
        entries[name] = (mode, data[end + 1:start].hex())
    return entries


def _blob_ids(git: GitObjectReader, commit: str, paths: tuple[str, ...]) -> dict[str, str]:
    kind, body = git.read(commit)
    if kind != "commit":
        raise _error(ErrorCode.IDENTITY_MISMATCH, "Git reference does not identify a commit")
    root = _line_oid(body, b"tree", len(commit))
    trees = {}
    blobs = {}
    for path in paths:
        object_id = root
        parts = path.encode("utf-8").split(b"/")
        for index, part in enumerate(parts):
            if object_id not in trees:
                trees[object_id] = _tree(git, object_id)
            try:
                mode, object_id = trees[object_id][part]
            except KeyError:
                raise _error(ErrorCode.TARGET_NOT_FOUND, "Git definition file was not found in the fixed commit") from None
            expected = {b"100644", b"100755"} if index == len(parts) - 1 else {b"40000"}
            if mode not in expected:
                raise _error(ErrorCode.INVALID_SNAPSHOT, "Git definition path must name a regular file")
        blobs[path] = object_id
    return blobs


def _read_blobs(git: GitObjectReader, blobs: dict[str, str]) -> dict[str, bytes]:
    contents = {}
    for path, object_id in blobs.items():
        kind, body = git.read(object_id)
        if kind != "blob":
            raise _error(ErrorCode.INVALID_SNAPSHOT, "Git definition entry does not contain file data")
        contents[path] = body
    return contents


def _read_remote(
    repository: str, revision: str, paths: tuple[str, ...],
) -> tuple[str, dict[str, bytes]]:
    with httpx.Client(
        trust_env=False, follow_redirects=False, timeout=30.0, transport=AnonymousHTTPTransport(),
    ) as client:
        try:
            remote = _RemoteGit(client, repository)
            commit = remote.commit(revision)
            if len(commit) != (64 if remote.object_format == "sha256" else 40):
                raise _error(ErrorCode.IDENTITY_MISMATCH, "Git commit does not match the repository object format")
            git = GitObjectReader.empty(remote.object_format)
            remote.fetch(git, commit, commit=True)
            blobs = _blob_ids(git, commit, paths)
            for identifier in sorted(set(blobs.values())):
                remote.fetch(git, identifier, commit=False)
        except httpx.HTTPError:
            raise _error(ErrorCode.SOURCE_UNAVAILABLE, "Remote Git definition access failed") from None
    return commit, _read_blobs(git, blobs)


def read_git_definitions(
    repository: str, revision: str | None, paths: tuple[str, ...], *, policy: ExecutionPolicy,
) -> tuple[str, dict[str, bytes]]:
    """Resolve one commit and read only the named regular definition files."""
    repository = text(repository)
    revision = "HEAD" if revision is None else text(revision)
    paths = tuple(relative_path(path) for path in paths)
    if not paths or len(paths) != len(set(paths)):
        raise ValidationError("Git retrieval requires distinct definition paths")
    remote = "://" in repository or "::" in repository
    if remote:
        if not policy.network_allowed:
            raise _error(ErrorCode.OFFLINE, "Remote Git definition access requires a network connection")
        if urlsplit(source_url(repository)).scheme not in {"http", "https"}:
            raise _error(ErrorCode.INVALID_ARGUMENT, "Remote Git definitions require HTTP or HTTPS")
    try:
        if remote:
            return _read_remote(repository, revision, paths)
        git = GitObjectReader(Path(repository).expanduser())
        commit = _local_commit(git, revision)
        return commit, _read_blobs(git, _blob_ids(git, commit, paths))
    except (KeyError, FileNotFoundError):
        raise _error(ErrorCode.TARGET_NOT_FOUND, "Git definition or repository object was not found") from None
    except ValidationError:
        raise _error(ErrorCode.INVALID_SNAPSHOT, "Git definition failed object validation") from None
