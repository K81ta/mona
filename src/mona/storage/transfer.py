"""Verify streamed bytes in private staging and publish only complete files."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import BinaryIO

import httpx

from mona.contracts.common import ExecutionPolicy
from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError
from mona.contracts.sources import (
    DistributionEvidence,
    EvidenceBasis,
    TransportLocation,
)
from mona.contracts.storage import (
    TransferBudget,
    TransferRequest,
    TransferReservation,
    TransferResult,
    TransferStatus,
)
from mona.core.canonical import _atomic_write_at, integer
from mona.core.errors import DataError
from mona.core.models import BsdChecksum, Content, Source
from mona.storage.budget import OperationBudget
from mona.storage.locks import directory_fd, process_lock
from mona.storage.transport import (
    Body,
    Representation,
    _TransportError,
    open_body,
    strong_etag,
)
from mona.transport import HTTP_TIMEOUT, RETRIES, RetryPolicy

_CHUNK_SIZE = 64 * 1024


def _problem(code: ErrorCode, message: str) -> OperationError:
    return OperationError(Diagnostic(code, message))


def _mismatch() -> OperationError:
    return _problem(ErrorCode.CONTENT_MISMATCH, "Downloaded bytes do not match the required size or checksum")


def _conflict() -> OperationError:
    return _problem(ErrorCode.PATH_CONFLICT, "Transfer staging destination is already occupied")


def _io_error() -> OperationError:
    return _problem(ErrorCode.IO_ERROR, "Cannot access private transfer staging")


@dataclass(frozen=True, slots=True)
class _Expectation:
    size: int | None
    checksums: tuple[tuple[str, str], ...]
    bsd_checksum: BsdChecksum | None = None

    @classmethod
    def from_request(cls, request: TransferRequest) -> _Expectation:
        return cls.from_evidence(request.expected, request.source, request.evidence)

    @classmethod
    def from_evidence(
        cls, expected: Content | None, source: Source | None, evidence: DistributionEvidence | None,
    ) -> _Expectation:
        evidence = evidence or DistributionEvidence()
        size = evidence.size
        checksums = dict(source.checksums) if source is not None else {}
        if expected is not None:
            if size not in {None, expected.size}:
                raise _mismatch()
            size = expected.size
            if checksums.setdefault("sha256", expected.sha256) != expected.sha256:
                raise _mismatch()
        for item in evidence.checksums:
            if item.basis is EvidenceBasis.HISTORICAL_RECORD and expected is None and not (
                evidence.immutable_version and evidence.current_version_confirmed
            ):
                continue
            if checksums.setdefault(item.algorithm, item.checksum) != item.checksum:
                raise _mismatch()
        source_bsd = source.bsd_checksum if source is not None else None
        evidence_bsd = evidence.bsd_checksum
        if source_bsd is not None and evidence_bsd not in {None, source_bsd}:
            raise _mismatch()
        bsd = source_bsd or evidence_bsd
        if bsd is not None and size is not None and (size + 1023) // 1024 != bsd.blocks:
            raise _mismatch()
        return cls(size, tuple(sorted(checksums.items())), bsd)

    def matches_content_pin(self, content: Content) -> bool | None:
        """Compare constraints that follow from a verified SHA-256 and size."""
        checksums = dict(self.checksums)
        if self.size not in {None, content.size} or checksums.pop("sha256", content.sha256) != content.sha256:
            return False
        if checksums or self.bsd_checksum is not None:
            return None
        return True


def evidence_from_pin(request: TransferRequest, *, content: Content) -> bool | None:
    """Use a verified pin to check request constraints without reading the file."""
    try:
        return _Expectation.from_request(request).matches_content_pin(content)
    except OperationError:
        return False


class _Measurement:
    def __init__(self, expected: _Expectation) -> None:
        self.size = 0
        self._measure_bsd = expected.bsd_checksum is not None
        self._bsd = 0
        self._digests = {
            algorithm: hashlib.new(algorithm, usedforsecurity=algorithm not in {"md5", "sha1"})
            for algorithm in {"sha256", *(algorithm for algorithm, _ in expected.checksums)}
        }

    def update(self, chunk: bytes) -> None:
        self.size += len(chunk)
        for digest in self._digests.values():
            digest.update(chunk)
        if self._measure_bsd:
            value = self._bsd
            for byte in chunk:
                value = (((value >> 1) | ((value & 1) << 15)) + byte) & 0xffff
            self._bsd = value

    @property
    def sha256(self) -> str:
        return self._digests["sha256"].hexdigest()

    @property
    def content(self) -> Content:
        return Content(self.sha256, self.size)

    def matches(self, expected: _Expectation) -> bool:
        bsd = expected.bsd_checksum
        return (
            expected.size in {None, self.size}
            and all(self._digests[name].hexdigest() == value for name, value in expected.checksums)
            and (bsd is None or (self._bsd, (self.size + 1023) // 1024) == (bsd.checksum, bsd.blocks))
        )

    def verify(self, expected: _Expectation) -> Content:
        if not self.matches(expected):
            raise _mismatch()
        return self.content


def _read_once(stream: BinaryIO, expected: _Expectation) -> _Measurement:
    measured = _Measurement(expected)
    for chunk in iter(lambda: stream.read(_CHUNK_SIZE), b""):
        measured.update(chunk)
    return measured


@contextmanager
def _open_at(parent: int, name: str, flags: int, mode: str, *, private: bool = False) -> Iterator[BinaryIO]:
    fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, mode=0o600, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or (private and (
            info.st_nlink != 1 or info.st_mode & 0o077 or info.st_uid != os.getuid()
        )):
            raise _conflict()
        with os.fdopen(fd, mode, closefd=False) as stream:
            yield stream
    finally:
        os.close(fd)


def _measure_file(path: Path, expected: _Expectation) -> _Measurement:
    try:
        with (directory_fd(path.parent) as parent,
              _open_at(parent, path.name, os.O_RDONLY, "rb") as stream):
            before = os.fstat(stream.fileno())
            measured = _read_once(stream, expected)
            after = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns,
            ):
                raise _mismatch()
            return measured
    except (OSError, ValueError):
        raise _io_error() from None


def verify_staged(path: Path, request: TransferRequest) -> Content:
    """Read a file once to verify the request's pin and upstream checksums."""
    expected = _Expectation.from_request(request)
    return _measure_file(path, expected).verify(expected)


def verify_staged_requests(
    path: Path, requests: tuple[TransferRequest, ...], *, expected: Content,
) -> tuple[bool, ...]:
    """Check independent request constraints against one measured file."""
    expectations = []
    algorithms = {"sha256": expected.sha256}
    for request in requests:
        try:
            requirement = _Expectation.from_request(request)
        except OperationError:
            expectations.append(None)
        else:
            expectations.append(requirement)
            algorithms.update(requirement.checksums)
    if not any(requirement is not None for requirement in expectations):
        return (False,) * len(requests)
    bsd = next((row.bsd_checksum for row in expectations if row is not None and row.bsd_checksum is not None), None)
    measured = _measure_file(path, _Expectation(expected.size, tuple(algorithms.items()), bsd))
    if (measured.sha256, measured.size) != (expected.sha256, expected.size):
        return (False,) * len(requests)
    return tuple(requirement is not None and measured.matches(requirement) for requirement in expectations)


class _Staging:
    def __init__(self, parent: int, path: Path, request_identity: str, *, public_only: bool) -> None:
        self.directory = parent
        self.name = path.name
        self.prefix = _prefix(path)
        self.metadata = f"{self.prefix}.json"
        self.identity = request_identity
        self.public_only = public_only
        self._part: tuple[str, os.stat_result] | None = None
        self._record: os.stat_result | None = None

    def existing(self, expected: _Expectation) -> Content | None:
        try:
            with _open_at(self.directory, self.name, os.O_RDONLY, "rb", private=True) as stream:
                if self.public_only or not any(algorithm == "sha256" for algorithm, _ in expected.checksums):
                    raise _conflict()
                return _read_once(stream, expected).verify(expected)
        except FileNotFoundError:
            return None
        except OSError:
            raise _conflict() from None

    def _owned(self, name: str, identity: os.stat_result) -> bool:
        try:
            current = os.stat(name, dir_fd=self.directory, follow_symlinks=False)
        except FileNotFoundError:
            return False
        if not os.path.samestat(identity, current) or current.st_nlink != 1:
            raise _conflict()
        return True

    def _discard_record(self) -> None:
        if self._record is not None and self._owned(self.metadata, self._record):
            os.unlink(self.metadata, dir_fd=self.directory)
        self._record = None

    def discard(self) -> None:
        has_part = self._part is not None and self._owned(*self._part)
        self._discard_record()
        if has_part:
            os.unlink(self._part[0], dir_fd=self.directory)
        self._part = None

    def save(self, stream: BinaryIO, measured: _Measurement, representation: Representation | None) -> bool:
        if (representation is None or measured.size == 0 or self._part is None
                or (representation.size is not None and measured.size >= representation.size)):
            return False
        stream.flush()
        os.fsync(stream.fileno())
        part_name, part = self._part
        record = json.dumps({
            "identity": self.identity, "url_sha256": representation.url_sha256,
            "etag": representation.etag, "size": representation.size,
            "prefix": measured.sha256, "offset": measured.size,
            "part": part_name, "device": part.st_dev, "inode": part.st_ino,
        }, ensure_ascii=True).encode("ascii")
        if len(record) > 4096:
            return False
        can_replace = self._record is not None and self._owned(self.metadata, self._record)
        try:
            _atomic_write_at(self.directory, self.metadata, record, overwrite=can_replace)
        except FileExistsError:
            raise _conflict() from None
        self._record = os.stat(self.metadata, dir_fd=self.directory, follow_symlinks=False)
        return True

    def _saved(self) -> tuple[dict, os.stat_result] | None:
        try:
            with _open_at(self.directory, self.metadata, os.O_RDONLY, "rb", private=True) as metadata:
                data = metadata.read(4097)
                identity = os.fstat(metadata.fileno())
        except FileNotFoundError:
            return None
        except OSError:
            raise _conflict() from None
        try:
            if len(data) > 4096:
                raise ValueError
            record = json.loads(data)
            if (type(record) is not dict or not re.fullmatch(r"[0-9a-f]{64}", record["identity"])
                    or not re.fullmatch(re.escape(self.prefix) + r"\.[0-9a-f]{32}\.part", record["part"])
                    or type(record["device"]) is not int or type(record["inode"]) is not int):
                raise ValueError
        except (ValueError, TypeError, KeyError, RecursionError):
            raise _conflict() from None
        return record, identity

    def _resume(self, stream: BinaryIO, expected: _Expectation, record: dict) -> tuple[_Measurement, Representation]:
        offset = integer(record["offset"])
        total = None if record["size"] is None else integer(record["size"])
        tag = strong_etag(record["etag"])
        if (record["identity"] != self.identity or not offset
                or offset != os.fstat(stream.fileno()).st_size or tag is None
                or total is not None and total <= offset or expected.size not in {None, total}
                or not re.fullmatch(r"[0-9a-f]{64}", record["url_sha256"])):
            raise ValueError
        measured = _read_once(stream, expected)
        if measured.size != offset or measured.sha256 != record["prefix"]:
            raise ValueError
        return measured, Representation(record["url_sha256"], tag, total)

    @contextmanager
    def open(self, expected: _Expectation) -> Iterator[tuple[BinaryIO, _Measurement, Representation | None]]:
        with ExitStack() as stack:
            saved = self._saved()
            if saved is not None:
                record, metadata = saved
                part_name = record["part"]
                try:
                    stream = stack.enter_context(_open_at(self.directory, part_name, os.O_RDWR, "r+b", private=True))
                    part = os.fstat(stream.fileno())
                except OSError:
                    raise _conflict() from None
                if (part.st_dev, part.st_ino) != (record["device"], record["inode"]):
                    raise _conflict()
                self._part, self._record = (part_name, part), metadata
                try:
                    measured, representation = self._resume(stream, expected, record)
                except (ValueError, TypeError, KeyError):
                    stack.close()
                    self.discard()
                else:
                    yield stream, measured, representation
                    return
            part_name = f"{self.prefix}.{secrets.token_hex(16)}.part"
            with _open_at(self.directory, part_name, os.O_CREAT | os.O_EXCL | os.O_RDWR, "w+b", private=True) as stream:
                self._part = (part_name, os.fstat(stream.fileno()))
                yield stream, _Measurement(expected), None

    def publish(self, stream: BinaryIO) -> None:
        stream.flush()
        os.fsync(stream.fileno())
        if self._part is None or not self._owned(*self._part):
            raise _conflict()
        part_name = self._part[0]
        self._discard_record()
        try:
            os.link(part_name, self.name, src_dir_fd=self.directory, dst_dir_fd=self.directory,
                    follow_symlinks=False)
        except FileExistsError:
            raise _conflict() from None
        os.unlink(part_name, dir_fd=self.directory)
        self._part = None
        os.fsync(self.directory)


def _prefix(path: Path) -> str:
    return f".mona-transfer-{hashlib.sha256(os.fsencode(path.name)).hexdigest()}"


def _request_identity(request: TransferRequest, expected: _Expectation) -> str:
    bsd = expected.bsd_checksum
    constraints = None if bsd is None else [bsd.checksum, bsd.blocks]
    data = json.dumps(
        [request.source.to_dict(), expected.size, expected.checksums, constraints, request.public_only],
        sort_keys=True, ensure_ascii=True,
    ).encode("ascii")
    return hashlib.sha256(data).hexdigest()


@contextmanager
def _staging(path: Path, request: TransferRequest, expected: _Expectation) -> Iterator[_Staging]:
    if path.name in {"", ".", ".."} or path.name.startswith(".mona-transfer-") or ".." in path.parts:
        raise _problem(ErrorCode.INVALID_PATH, "Invalid transfer staging path")
    lock = f"{_prefix(path)}.lock"
    with directory_fd(path.parent) as parent, process_lock(path.parent / lock):
        yield _Staging(parent, path, _request_identity(request, expected), public_only=request.public_only)


@dataclass(slots=True)
class _Received:
    count: int = 0


@dataclass(frozen=True, slots=True)
class _Budgets:
    primary: TransferBudget
    policy: OperationBudget | None = None

    @contextmanager
    def reserve(self, size: int | None) -> Iterator[tuple[TransferReservation, ...]]:
        with ExitStack() as resources:
            reservations = [resources.enter_context(self.primary.reserve(size))]
            if self.policy is not None:
                reservations.append(resources.enter_context(self.policy.reserve(size)))
            yield tuple(reservations)


@dataclass(slots=True)
class _BoundBudget:
    budget: OperationBudget
    accounted_before: int
    users: int = 1


_ACTIVE_BUDGETS: dict[int, _BoundBudget] = {}
_ACTIVE_LOCK = Lock()


@contextmanager
def _operation_budgets(budget: TransferBudget, policy: ExecutionPolicy) -> Iterator[_Budgets]:
    limit = policy.max_download_bytes
    if isinstance(budget, OperationBudget):
        if limit is not None:
            budget.apply_limit(limit, allow_unknown_size=policy.allow_unknown_size)
        yield _Budgets(budget)
        return
    key = id(budget)
    with _ACTIVE_LOCK:
        active = _ACTIVE_BUDGETS.get(key)
        if active is None and limit is not None:
            accounted_before = budget.consumed_bytes
            supplemental = OperationBudget(max(0, limit - accounted_before),
                                           allow_unknown_size=policy.allow_unknown_size)
            active = _BoundBudget(supplemental, accounted_before)
            _ACTIVE_BUDGETS[key] = active
        elif active is not None:
            if limit is not None:
                active.budget.apply_limit(max(0, limit - active.accounted_before),
                                          allow_unknown_size=policy.allow_unknown_size)
            active.users += 1
    try:
        yield _Budgets(budget, None if active is None else active.budget)
    finally:
        if active is not None:
            with _ACTIVE_LOCK:
                active.users -= 1
                if not active.users:
                    del _ACTIVE_BUDGETS[key]


def _copy_body(body: Body, stream: BinaryIO, measured: _Measurement, budget: _Budgets, received: _Received) -> None:
    delivered = 0
    with budget.reserve(body.length) as reservations:
        while True:
            remaining = [reservation.remaining_bytes for reservation in reservations]
            remaining.append(None if body.length is None else body.length - delivered)
            allowance = min((value for value in remaining if value is not None), default=_CHUNK_SIZE)
            # One byte can establish an overrun for chunked or EOF-delimited bodies.
            chunk = body.read(min(_CHUNK_SIZE, allowance + 1))
            if not chunk:
                break
            length = len(chunk)
            received.count += length
            error = None
            for reservation in reservations:
                try:
                    reservation.consume(length)
                except OperationError as exc:
                    error = exc
            if error is not None:
                raise error
            delivered += length
            if body.length is not None and delivered > body.length:
                raise _mismatch()
            if allowance < length:
                raise _problem(ErrorCode.BUDGET_EXCEEDED, "Download byte budget exceeded")
            stream.write(chunk)
            measured.update(chunk)
    if body.length is not None and delivered != body.length:
        raise _TransportError(ErrorCode.TRANSFER_INTERRUPTED, "Download connection ended early", retryable=True)


def _failure(request: TransferRequest, diagnostic: Diagnostic, received: int = 0) -> TransferResult:
    status = (TransferStatus.INTERRUPTED if diagnostic.code is ErrorCode.TRANSFER_INTERRUPTED else TransferStatus.FAILED)
    return TransferResult(request.key, request.source, status, received, diagnostics=(diagnostic,))


def _complete(request: TransferRequest, content: Content, received: int = 0) -> TransferResult:
    return TransferResult(request.key, request.source, TransferStatus.COMPLETE, received, content)


def _groups(batch: tuple[TransferRequest, ...]) -> tuple[tuple[int, ...], ...]:
    groups: dict[object, list[int]] = {}
    for index, request in enumerate(batch):
        try:
            expected = _Expectation.from_request(request)
        except OperationError:
            key: object = index
        else:
            # Public verification must prove accessibility for each Source.
            fixed = expected.size is not None and any(name == "sha256" for name, _ in expected.checksums)
            if request.public_only:
                key = index
            elif fixed:
                key = (expected,)
            else:
                key = (expected, request.source, request.locations)
        groups.setdefault(key, []).append(index)
    return tuple(tuple(group) for group in groups.values())


class TransferEngine:
    """Run a batch with bounded parallelism, accounting for all body attempts."""

    def __init__(self, *, retry: RetryPolicy | None = None, timeout: httpx.Timeout | float = HTTP_TIMEOUT,
                 retries: int = RETRIES, body_opener=None) -> None:
        self.retry = retry
        self.timeout = timeout if isinstance(timeout, httpx.Timeout) else httpx.Timeout(timeout)
        self.retries = integer(retries)
        self._open_body = body_opener

    def preflight(self, requests: Iterable[TransferRequest], *, policy: ExecutionPolicy,
                  budget: TransferBudget) -> tuple[TransferResult, ...] | None:
        """Check the full new-transfer projection without filesystem or network I/O."""
        batch = tuple(requests)
        if not batch:
            return None
        if not policy.network_allowed:
            diagnostic = Diagnostic(ErrorCode.OFFLINE, "Offline policy forbids network transfer")
        elif not policy.body_download_allowed:
            diagnostic = Diagnostic(ErrorCode.DOWNLOAD_DISABLED, "Download policy forbids body transfer")
        else:
            limits = []
            if policy.max_download_bytes is not None:
                limits.append(policy.max_download_bytes - budget.consumed_bytes)
            if isinstance(budget, OperationBudget) and budget.remaining_bytes is not None:
                limits.append(budget.remaining_bytes)
            predicted = 0
            unknown = False
            for group in _groups(batch):
                try:
                    expected = _Expectation.from_request(batch[group[0]])
                except OperationError:
                    continue
                if expected.size is None:
                    unknown = True
                else:
                    predicted += expected.size
            if limits and predicted > min(limits):
                diagnostic = Diagnostic(ErrorCode.BUDGET_EXCEEDED, "Planned downloads exceed the download byte budget")
            elif (unknown and (policy.max_download_bytes is not None and not policy.allow_unknown_size
                              or isinstance(budget, OperationBudget) and budget.max_bytes is not None
                              and not budget.allow_unknown_size)):
                diagnostic = Diagnostic(ErrorCode.UNKNOWN_SIZE, "Download size is unknown")
            else:
                return None
        return tuple(_failure(item, diagnostic) for item in batch)

    def acquire(self, requests: Iterable[TransferRequest], *, policy: ExecutionPolicy,
                budget: TransferBudget) -> tuple[TransferResult, ...]:
        batch = tuple(requests)
        with _operation_budgets(budget, policy) as budgets:
            rejected = self.preflight(batch, policy=policy, budget=budget)
            if rejected is not None or not batch:
                return rejected or ()
            return self._acquire(batch, policy, budgets)

    def _acquire(self, batch: tuple[TransferRequest, ...], policy: ExecutionPolicy,
                 budgets: _Budgets) -> tuple[TransferResult, ...]:
        paths: dict[Path, int] = {}
        conflicted: set[int] = set()
        groups = _groups(batch)
        for group in groups:
            for index in group:
                occupant = paths.setdefault(batch[index].staging_path.absolute(), group[0])
                if occupant != group[0]:
                    conflicted.update((occupant, group[0]))
        retry = self.retry if self.retry is not None else RetryPolicy()

        def dispatch(group: tuple[int, ...]) -> dict[int, TransferResult]:
            if group[0] in conflicted:
                return {index: _failure(batch[index], _conflict().diagnostic) for index in group}
            return self._group(batch, group, policy=policy, budgets=budgets, retry=retry)

        results: dict[int, TransferResult] = {}
        known, unknown = [], []
        for group in groups:
            request = batch[group[0]]
            (known if request.expected is not None or request.evidence.size is not None else unknown).append(group)
        with ThreadPoolExecutor(max_workers=min(policy.concurrency, len(groups))) as workers:
            try:
                for result in workers.map(dispatch, known):
                    results.update(result)
                for group in unknown:
                    results.update(dispatch(group))
            except KeyboardInterrupt:
                retry.cancel()
                raise
        return tuple(results[index] for index in range(len(batch)))

    def _group(self, batch: tuple[TransferRequest, ...], group: tuple[int, ...], *, policy: ExecutionPolicy,
               budgets: _Budgets, retry: RetryPolicy) -> dict[int, TransferResult]:
        first = next((index for index in group if batch[index].locations), group[0])
        request = batch[first]
        received = _Received()
        try:
            expected = _Expectation.from_request(request)
            locations = tuple(dict.fromkeys(location for index in group for location in batch[index].locations))
            with _staging(request.staging_path, request, expected) as staging:
                content = staging.existing(expected)
                if content is None:
                    content = self._download(staging, expected, locations, retry, budgets, received)
                else:
                    staging.discard()
        except (OSError, ValueError):
            diagnostic = _io_error().diagnostic
        except OperationError as exc:
            diagnostic = exc.diagnostic
        except DataError:
            diagnostic = Diagnostic(ErrorCode.TRANSFER_INTERRUPTED, "Download was interrupted", retryable=True)
        else:
            results = {first: _complete(request, content, received.count)}
            for index in group:
                if index != first:
                    results[index] = self._duplicate(batch[index], request.staging_path, content, policy)
            return results
        return {index: _failure(batch[index], diagnostic, received.count if index == first else 0) for index in group}

    def _download(self, staging: _Staging, expected: _Expectation, locations: tuple[TransportLocation, ...],
                  retry: RetryPolicy, budgets: _Budgets, received: _Received) -> Content:
        if not locations:
            raise _problem(ErrorCode.SOURCE_UNAVAILABLE, "No download location is available")
        keep = False
        try:
            with staging.open(expected) as (stream, measured, representation):
                failure: OperationError = _problem(ErrorCode.TRANSFER_FAILED, "Download could not be completed")
                for location in locations:
                    attempts = 0
                    while True:
                        try:
                            opener = self._open_body or open_body
                            with opener(location, offset=measured.size, representation=representation,
                                        expected_size=expected.size, public_only=staging.public_only,
                                        timeout=self.timeout, retry=retry, attempt=attempts) as body:
                                if not body.offset:
                                    stream.seek(0)
                                    stream.truncate()
                                    measured = _Measurement(expected)
                                representation = body.representation
                                _copy_body(body, stream, measured, budgets, received)
                            if representation is not None and representation.size not in {None, measured.size}:
                                continue
                            content = measured.verify(expected)
                            staging.publish(stream)
                            return content
                        except _TransportError as exc:
                            failure = exc
                            if exc.diagnostic.code is ErrorCode.TRANSFER_REPRESENTATION_CHANGED:
                                stream.seek(0)
                                stream.truncate()
                                measured, representation = _Measurement(expected), None
                            keep = staging.save(stream, measured, representation)
                            if not exc.diagnostic.retryable or attempts >= self.retries:
                                break
                            retry.pause(exc.delay if exc.delay is not None else retry.delay(attempts))
                            attempts += 1
                        except OperationError as exc:
                            failure = exc
                            keep = exc.diagnostic.code is ErrorCode.BUDGET_EXCEEDED and staging.save(
                                stream, measured, representation,
                            )
                            if exc.diagnostic.code in {ErrorCode.BUDGET_EXCEEDED, ErrorCode.UNKNOWN_SIZE}:
                                raise
                            break
                raise failure
        finally:
            if not keep:
                staging.discard()

    @staticmethod
    def _duplicate(request: TransferRequest, source: Path, content: Content, policy: ExecutionPolicy) -> TransferResult:
        if source.absolute() == request.staging_path.absolute():
            return _complete(request, content)
        try:
            expected = _Expectation.from_request(request)
            with _staging(request.staging_path, request, expected) as staging:
                if staging.existing(expected) is None:
                    if not policy.allow_copy:
                        raise _problem(ErrorCode.COPY_DISABLED, "Transfer policy forbids copying to another staging path")
                    staging.discard()
                    try:
                        with (directory_fd(source.parent) as directory,
                              _open_at(directory, source.name, os.O_RDONLY, "rb", private=True) as original,
                              staging.open(expected) as (stream, _, _)):
                            stream.seek(0)
                            stream.truncate()
                            measured = _Measurement(expected)
                            for chunk in iter(lambda: original.read(_CHUNK_SIZE), b""):
                                measured.update(chunk)
                                stream.write(chunk)
                            if measured.verify(expected) != content:
                                raise _mismatch()
                            staging.publish(stream)
                    finally:
                        staging.discard()
            return _complete(request, content)
        except (OSError, ValueError):
            return _failure(request, _io_error().diagnostic)
        except OperationError as exc:
            return _failure(request, exc.diagnostic)
