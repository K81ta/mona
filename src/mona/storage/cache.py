"""Private, verified SHA-256 content storage and acquisition records."""

from __future__ import annotations

import errno
import hashlib
import os
import re
import secrets
import stat
import tempfile
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError
from mona.contracts.sources import EvidenceBasis
from mona.contracts.storage import (
    CacheRemoval,
    CacheRemovalPlan,
    CacheStats,
    FileVerification,
    LocatedContent,
    LookupStatus,
    StorageTier,
    StoreLookup,
    StoreQuery,
)
from mona.core.canonical import (
    ValidationError,
    _atomic_write_at,
    canonicalize,
    fields,
    loads,
)
from mona.core.models import Content
from mona.core.state import Availability, FileIdentity, Verification, _open_regular

from .locks import CopyLocks, directory_fd, is_durable_recovery_path, process_lock
from .transfer import _Expectation
from .transfer import _Measurement as _ByteMeasurement

_SHA256 = re.compile(r"[0-9a-f]{64}")
_CURRENT_BASES = frozenset({EvidenceBasis.CURRENT_UPSTREAM, EvidenceBasis.USER_EXPECTATION, EvidenceBasis.MEASURED_BYTES})
_CHUNK = 1024 * 1024
_RECORD_MAX_BYTES = 4096
_UNSAFE_PATH = {errno.ELOOP, errno.ENOTDIR, errno.EINVAL}


def _error(code: ErrorCode, message: str) -> OperationError:
    return OperationError(Diagnostic(code, message))


def _checksums(query: StoreQuery) -> tuple[tuple[str, str], ...]:
    if query.evidence is None:
        return ()
    return tuple(sorted({
        (item.algorithm, item.checksum)
        for item in query.evidence.checksums
        if item.basis in _CURRENT_BASES
    }))


def expected_content(query: StoreQuery) -> Content | None:
    """Return a fixed pin or the object address implied by current expectations."""
    if query.content is not None:
        return query.content
    if query.evidence is not None and query.evidence.size is not None:
        sha256 = {value for algorithm, value in _checksums(query) if algorithm == "sha256"}
        if len(sha256) == 1:
            return Content(sha256.pop(), query.evidence.size)
    return None


def distribution_lock_key(query: StoreQuery) -> str | None:
    """Identify an unpinned acquisition when current evidence supports reuse."""
    source, evidence = query.source, query.evidence
    if source is None or source.provider == "local" or evidence is None:
        return None
    fields_from_source = [source.provider, source.accession, source.distribution, source.member]
    try:
        constraints = _Expectation.from_evidence(None, source, evidence)
    except OperationError:
        return None
    if source.provider == "url":
        fields_from_source.append(source.url)
    if _checksums(query) and evidence.size is not None:
        basis = "checksums"
    elif (
        source.provider != "url"
        and evidence.immutable_version
        and evidence.current_version_confirmed
    ):
        # A concrete archive distribution and member are required for reuse
        # without a current checksum. A mutable URL has no such coordinates.
        # Include any current constraints in the acquisition identity.
        basis = "version"
    else:
        return None
    proof = [
        basis, evidence.immutable_version, constraints.size, constraints.checksums,
        constraints.bsd_checksum.to_dict() if constraints.bsd_checksum is not None else None,
    ]
    return hashlib.sha256(canonicalize([fields_from_source, proof])).hexdigest()


def _default_root() -> Path:
    xdg = os.environ.get("XDG_CACHE_HOME")
    if xdg and Path(xdg).is_absolute():
        return Path(xdg) / "mona"
    return Path.home() / ".cache" / "mona"


def _regular_at(parent: int, name: str) -> os.stat_result:
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode):
        raise OSError(errno.EINVAL, "Expected a regular cache file")
    return info


def _read_fd(parent: int, name: str) -> int:
    return os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)


def _unchanged(parent: int, name: str, fd: int, identity: FileIdentity) -> bool:
    return identity == FileIdentity.from_stat(os.fstat(fd)) == FileIdentity.from_stat(
        _regular_at(parent, name)
    )


@dataclass(frozen=True, slots=True)
class _Measurement:
    measured: _ByteMeasurement
    info: os.stat_result

    @property
    def content(self) -> Content:
        return self.measured.content

    @property
    def identity(self) -> FileIdentity:
        return FileIdentity.from_stat(self.info)


def _measure_at(
    parent: int, name: str, *, constraints: _Expectation | None = None, sync: bool = False,
) -> _Measurement:
    initial = FileIdentity.from_stat(_regular_at(parent, name))
    with os.fdopen(_read_fd(parent, name), "rb") as handle:
        fd = handle.fileno()
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or initial != FileIdentity.from_stat(info):
            raise OSError(errno.EAGAIN, "File changed during verification")
        measured = _ByteMeasurement(constraints or _Expectation(None, ()))
        while chunk := handle.read(_CHUNK):
            measured.update(chunk)
        if sync:
            os.fsync(fd)
        if not _unchanged(parent, name, fd, initial) or measured.size != info.st_size:
            raise OSError(errno.EAGAIN, "File changed during verification")
    return _Measurement(measured, info)


def _read_record(path: Path) -> object:
    with directory_fd(path.parent) as parent:
        _regular_at(parent, path.name)
        with os.fdopen(_read_fd(parent, path.name), "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise OSError(errno.EINVAL, "Expected a regular cache record")
            data = handle.read(_RECORD_MAX_BYTES + 1)
    if len(data) > _RECORD_MAX_BYTES:
        raise ValidationError("Cache record exceeds maximum size")
    return loads(data)


def _write_record(path: Path, value: dict) -> None:
    with directory_fd(path.parent, create=True) as parent:
        _atomic_write_at(parent, path.name, canonicalize(value), overwrite=True)


def _unlink(path: Path) -> None:
    try:
        with directory_fd(path.parent) as parent:
            os.unlink(path.name, dir_fd=parent)
            os.fsync(parent)
    except FileNotFoundError:
        pass


def _same_renamed_file(before: os.stat_result, after: os.stat_result) -> bool:
    # The rename itself changes ctime on some filesystems.
    return os.path.samestat(before, after) and (before.st_size, before.st_mtime_ns, before.st_nlink) == (
        after.st_size, after.st_mtime_ns, after.st_nlink,
    )


@dataclass(frozen=True, slots=True)
class _ParkedFile:
    parent: int
    name: str
    quarantine: int
    parked_name: str

    def stat(self) -> os.stat_result:
        return os.stat(self.parked_name, dir_fd=self.quarantine, follow_symlinks=False)

    def restore(self) -> None:
        """Restore without overwriting a concurrent entry, or preserve the bytes in quarantine."""
        try:
            os.link(self.parked_name, self.name, src_dir_fd=self.quarantine,
                    dst_dir_fd=self.parent, follow_symlinks=False)
        except OSError:
            return
        os.fsync(self.parent)
        self.delete()

    def delete(self) -> None:
        os.unlink(self.parked_name, dir_fd=self.quarantine)
        os.fsync(self.quarantine)


def _park_file(
    parent: int, name: str, quarantine: int, expected: os.stat_result,
) -> _ParkedFile:
    parked_name = f"{name}.{secrets.token_hex(16)}"
    parked = _ParkedFile(parent, name, quarantine, parked_name)
    os.rename(name, parked_name, src_dir_fd=parent, dst_dir_fd=quarantine)
    try:
        if not _same_renamed_file(expected, parked.stat()):
            raise OSError(errno.EAGAIN, "Cache object changed during isolation")
        os.fsync(quarantine)
        os.fsync(parent)
    except OSError:
        parked.restore()
        raise
    return parked


class PrivateCache:
    """A user-private cache with independent per-object and acquisition locks.

    Usage reports per-file allocated blocks where the filesystem exposes them.
    A removal estimate remains unknown when deleting files with possible shared
    extents. Cache links are never advertised as trusted. The removal callbacks must
    attest that references are inactive and supply independent known copies.
    They run under object locks and must not enter project or cache locks.
    """

    def __init__(
        self,
        root: Path | None = None,
        *,
        enabled: bool = True,
        read_only: bool = False,
        active_references: Callable[[Content], bool | None] | None = None,
        recovery_paths: Callable[[Content], Iterable[Path]] | None = None,
    ) -> None:
        selected = Path(root).expanduser().absolute() if root is not None else _default_root()
        if ".." in selected.parts or not selected.name:
            raise ValidationError("Cache root must be a normalized directory below the filesystem root")
        self.root = selected.parent.resolve() / selected.name
        self.enabled = enabled
        self.read_only = read_only
        self._active_references = active_references
        self._recovery_paths = recovery_paths

    expected_content = staticmethod(expected_content)
    distribution_lock_key = staticmethod(distribution_lock_key)

    @property
    def writable(self) -> bool:
        return self.enabled and not self.read_only

    def _require_writable(self) -> None:
        if not self.writable:
            raise _error(ErrorCode.PERMISSION_DENIED, "Private cache writes are disabled")

    def object_path(self, content: Content) -> Path:
        """Return the only cache path authorized for this Content."""
        return self._object(content.sha256)

    def _object(self, sha256: str) -> Path:
        return self.root / "objects" / "sha256" / sha256[:2] / sha256

    def _record(self, sha256: str) -> Path:
        return self.root / "index" / "sha256" / sha256[:2] / f"{sha256}.json"

    def _acquisition(self, key: str) -> Path:
        return self.root / "acquisitions" / key[:2] / f"{key}.json"

    @contextmanager
    def _lock(self, namespace: str, key: str) -> Iterator[None]:
        base = self.root / "locks" / namespace / key[:2]
        with directory_fd(base, create=True):
            pass
        with process_lock(base / key):
            yield

    def _ensure_maintenance_guard(self) -> None:
        # Opening the guard without flock is safe while another thread or
        # process holds an object lock. Do not invert the cleanup lock order.
        with directory_fd(self.root / "locks", create=True) as parent:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            created = True
            try:
                fd = os.open("maintenance", flags | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
            except FileExistsError:
                fd = os.open("maintenance", flags, dir_fd=parent)
                created = False
            try:
                guard = os.fstat(fd)
                if not stat.S_ISREG(guard.st_mode) or guard.st_nlink != 1:
                    raise OSError(errno.EINVAL, "Maintenance guard must be a private regular file")
                if created:
                    os.fsync(parent)
            finally:
                os.close(fd)

    @contextmanager
    def _maintenance_lock(self, *, shared: bool, create: bool) -> Iterator[None]:
        directory = self.root / "locks"
        if create:
            with directory_fd(directory, create=True):
                pass
        with process_lock(directory / "maintenance", shared=shared, create=create):
            yield

    @contextmanager
    def protect_recovery(self) -> Iterator[bool]:
        """Hold a read guard while another store relies on this cache as a backup."""
        with ExitStack() as stack:
            guarded = False
            if self.enabled:
                try:
                    if self.writable:
                        self._ensure_maintenance_guard()
                    stack.enter_context(self._maintenance_lock(shared=True, create=False))
                    guarded = True
                except OSError:
                    pass
            yield guarded

    def _located(self, expected: Content, status: LookupStatus) -> LocatedContent:
        return LocatedContent(self._object(expected.sha256), StorageTier.PRIVATE_CACHE, status, expected)

    def _read_acquisition(self, key: str) -> Content | None:
        try:
            return Content.from_dict(_read_record(self._acquisition(key)))
        except (OSError, ValidationError):
            return None

    def _lookup(self, expected: Content) -> LocatedContent | None:
        try:
            value = fields(_read_record(self._record(expected.sha256)), {"content", "identity"})
            if Content.from_dict(value["content"]) != expected:
                return None
            path = self._object(expected.sha256)
            with directory_fd(path.parent) as parent:
                info = _regular_at(parent, path.name)
            if info.st_size != expected.size:
                return None
            status = (
                LookupStatus.VERIFIED_RECORD
                if value["identity"] == FileIdentity.from_stat(info).to_json()
                else LookupStatus.NEEDS_VERIFICATION
            )
            return self._located(expected, status)
        except (OSError, ValidationError):
            return None

    def find(self, queries: tuple[StoreQuery, ...]) -> tuple[StoreLookup, ...]:
        results = []
        for query in queries:
            location = None
            if self.enabled:
                expected = expected_content(query)
                if expected is None and (key := distribution_lock_key(query)) is not None:
                    expected = self._read_acquisition(key)
                if expected is not None:
                    location = self._lookup(expected)
            results.append(StoreLookup(query.key, (location,) if location is not None else ()))
        return tuple(results)

    def _record_object(self, measured: Content, info: os.stat_result) -> None:
        _write_record(self._record(measured.sha256), {
            "content": measured.to_dict(), "identity": FileIdentity.from_stat(info).to_json(),
        })

    def _quarantine(self, parent: int, name: str, identity: FileIdentity) -> None:
        """Isolate a changed object under its lock without deleting linked bytes."""
        with directory_fd(self.root / "quarantine", create=True) as quarantine:
            current = _regular_at(parent, name)
            if FileIdentity.from_stat(current) != identity:
                raise OSError(errno.EAGAIN, "Cache object changed before quarantine")
            _park_file(parent, name, quarantine, current)
        _unlink(self._record(name))

    def _verify_locked(
        self, expected: Content, *, constraints: _Expectation | None = None,
        quarantine: bool = True, remember: bool = False,
    ) -> FileVerification:
        path = self._object(expected.sha256)
        try:
            with directory_fd(path.parent) as parent:
                measurement = _measure_at(parent, path.name, constraints=constraints)
                actual = measurement.content
                if actual.sha256 != expected.sha256 and self.writable and quarantine:
                    self._quarantine(parent, path.name, measurement.identity)
                matches = actual == expected and (constraints is None or measurement.measured.matches(constraints))
                if matches and remember:
                    self._record_object(expected, measurement.info)
        except FileNotFoundError:
            return FileVerification(expected, Availability.MISSING, Verification.NOT_CHECKED)
        except OSError as exc:
            if exc.errno in _UNSAFE_PATH:
                return FileVerification(expected, Availability.CONFLICT, Verification.MISMATCH, diagnostics=(
                    Diagnostic(ErrorCode.CACHE_CORRUPT, "Cache path does not name a regular object"),
                ))
            return FileVerification(expected, Availability.UNKNOWN, Verification.UNKNOWN, diagnostics=(
                Diagnostic(ErrorCode.IO_ERROR, "Cache object changed or could not be read"),
            ))

        if not matches:
            return FileVerification(expected, Availability.AVAILABLE, Verification.MISMATCH, actual, (
                Diagnostic(ErrorCode.CACHE_CORRUPT, "Cache object does not match the expected bytes"),
            ))
        return FileVerification(expected, Availability.AVAILABLE, Verification.VERIFIED, actual)

    def _verify(self, content: Content, *, quarantine: bool = True) -> FileVerification:
        if not self.enabled:
            return FileVerification(content, Availability.MISSING, Verification.NOT_CHECKED)
        if self.writable and quarantine:
            # Avoid creating lock directories for an object that is absent.
            try:
                path = self.object_path(content)
                with directory_fd(path.parent) as parent:
                    _regular_at(parent, path.name)
            except FileNotFoundError:
                return FileVerification(content, Availability.MISSING, Verification.NOT_CHECKED)
            except OSError:
                pass
            else:
                try:
                    with self._lock("content", content.sha256):
                        return self._verify_locked(content)
                except OSError:
                    pass
        return self._verify_locked(content, quarantine=False)

    def verify(self, contents: tuple[Content, ...]) -> tuple[FileVerification, ...]:
        return tuple(self._verify(content) for content in contents)

    def verify_location(
        self, location: LocatedContent, *, expected: Content, quarantine: bool = True,
    ) -> FileVerification:
        if (
            location.tier is not StorageTier.PRIVATE_CACHE
            or location.path != self.object_path(expected)
            or location.content not in {None, expected}
        ):
            return FileVerification(expected, Availability.CONFLICT, Verification.UNKNOWN, diagnostics=(
                Diagnostic(ErrorCode.INVALID_PATH, "Location is outside the expected cache object path"),
            ))
        return self._verify(expected, quarantine=quarantine)

    def _strict_hit(self, expected: Content, query: StoreQuery) -> LocatedContent | None:
        constraints = _Expectation.from_evidence(query.content, query.source, query.evidence)
        result = self._verify_locked(expected, constraints=constraints, remember=True)
        if result.verification is not Verification.VERIFIED:
            return None
        return self._located(expected, LookupStatus.VERIFIED_RECORD)

    @contextmanager
    def writer(self, query: StoreQuery) -> Iterator[_Writer]:
        self._require_writable()
        with ExitStack() as stack:
            try:
                self._ensure_maintenance_guard()
                writer = self._open_writer(query, stack)
            except OSError as exc:
                if exc.errno in _UNSAFE_PATH or exc.errno == errno.EEXIST:
                    raise _error(ErrorCode.PATH_CONFLICT, "Cache staging path is unsafe") from exc
                raise _error(ErrorCode.IO_ERROR, "Private cache staging could not be opened") from exc
            yield writer

    def _open_writer(self, query: StoreQuery, stack: ExitStack) -> _Writer:
        expected = expected_content(query)
        distribution = distribution_lock_key(query)
        stage_key = expected.sha256 if expected is not None else distribution
        if expected is not None:
            stack.enter_context(self._lock("content", expected.sha256))
            existing = self._strict_hit(expected, query)
        elif distribution is not None:
            stack.enter_context(self._lock("distribution", distribution))
            prior = self._read_acquisition(distribution)
            existing = None
            if prior is not None:
                with self._lock("content", prior.sha256):
                    existing = self._strict_hit(prior, query)
        else:
            existing = None
        if stage_key is None:
            stage_base = self.root / "staging"
            with directory_fd(stage_base, create=True):
                pass
            stage = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=stage_base))) / "data"
        else:
            namespace = "content" if expected is not None else "distribution"
            stage = self.root / "staging" / namespace / stage_key[:2] / stage_key / "data"
            with directory_fd(stage.parent, create=True):
                pass
            _unlink(stage)
            stack.callback(_unlink, stage)
        writer = _Writer(self, query, stage, existing, expected, distribution)
        stack.callback(writer._close)
        return writer

    def matches_publication(self, location: LocatedContent, identity: FileIdentity) -> bool:
        content = location.content
        if content is None or location.tier is not StorageTier.PRIVATE_CACHE or location.path != self.object_path(content):
            return False
        try:
            with directory_fd(location.path.parent) as parent, _open_regular(parent, location.path.name) as (file, info):
                return FileIdentity.from_stat(info) == identity and _unchanged(
                    parent, location.path.name, file.fileno(), identity,
                )
        except OSError:
            return False

    def _publish(self, stage: Path, content: Content, query: StoreQuery) -> tuple[LocatedContent, FileIdentity | None]:
        if not stage.is_relative_to(self.root / "staging"):
            raise _error(ErrorCode.INVALID_PATH, "Staged bytes are outside the private cache")
        target = self._object(content.sha256)
        constraints = _Expectation.from_evidence(query.content, query.source, query.evidence)
        with directory_fd(stage.parent) as source:
            measured = _measure_at(source, stage.name, constraints=constraints, sync=True)
            if measured.content != content or not measured.measured.matches(constraints):
                raise _error(ErrorCode.CONTENT_MISMATCH, "Staged bytes do not match the expected content")
            if measured.info.st_nlink != 1 or measured.info.st_uid != os.getuid():
                raise _error(ErrorCode.PATH_CONFLICT, "Cache staging must contain an independent file")
            existing = self._strict_hit(content, query)
            if existing is not None:
                return existing, None

            with directory_fd(target.parent, create=True) as destination:
                if FileIdentity.from_stat(_regular_at(source, stage.name)) != measured.identity:
                    raise _error(ErrorCode.CONTENT_MISMATCH, "Cache staging changed before publication")
                os.link(stage.name, target.name, src_dir_fd=source, dst_dir_fd=destination,
                        follow_symlinks=False)
                try:
                    linked = _regular_at(destination, target.name)
                    named = _regular_at(source, stage.name)
                    if (not os.path.samestat(linked, measured.info)
                            or not os.path.samestat(named, linked)
                            or linked.st_size != measured.info.st_size
                            or linked.st_mtime_ns != measured.info.st_mtime_ns):
                        raise _error(ErrorCode.CONTENT_MISMATCH, "Cache staging changed during publication")
                except (OperationError, OSError):
                    self._discard_failed_publication(destination, target.name, measured.info)
                    raise
                os.unlink(stage.name, dir_fd=source)
                os.fsync(destination)
                os.fsync(source)
                published = _regular_at(destination, target.name)
                if not _same_renamed_file(measured.info, published) or published.st_nlink != 1:
                    self._discard_failed_publication(destination, target.name, measured.info)
                    raise _error(ErrorCode.CONTENT_MISMATCH, "Cache object changed before it was recorded")
                self._record_object(content, published)
        return self._located(content, LookupStatus.VERIFIED_RECORD), FileIdentity.from_stat(published)

    def _discard_failed_publication(
        self, parent: int, name: str, published: os.stat_result,
    ) -> None:
        # Only remove the link this writer made. A foreign replacement keeps
        # its original name or its private quarantine entry if restoring races.
        try:
            current = _regular_at(parent, name)
            if not os.path.samestat(current, published):
                return
            with directory_fd(self.root / "quarantine", create=True) as quarantine:
                parked = _park_file(parent, name, quarantine, current)
                parked.delete()
        except OSError:
            pass

    def _object_digests(self) -> Iterator[str]:
        try:
            with directory_fd(self.root / "objects" / "sha256") as root:
                for shard in sorted(os.listdir(root)):
                    if re.fullmatch(r"[0-9a-f]{2}", shard) is None:
                        continue
                    try:
                        fd = os.open(shard, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
                    except OSError as exc:
                        if exc.errno in _UNSAFE_PATH or exc.errno == errno.ENOENT:
                            continue
                        raise
                    try:
                        for name in sorted(os.listdir(fd)):
                            if name.startswith(shard) and _SHA256.fullmatch(name):
                                yield name
                    finally:
                        os.close(fd)
        except FileNotFoundError:
            pass

    def contents(self) -> tuple[Content, ...]:
        """List the expected digests and observed sizes for cache verification."""
        entries = []
        if self.enabled:
            for digest in self._object_digests():
                path = self._object(digest)
                try:
                    with directory_fd(path.parent) as parent:
                        info = _regular_at(parent, path.name)
                except OSError:
                    continue
                entries.append(Content(digest, info.st_size))
        return tuple(entries)

    def usage(self) -> CacheStats:
        entries = size = 0
        physical: int | None = 0
        if not self.enabled:
            return CacheStats(entries, size, physical)
        for digest in self._object_digests():
            path = self._object(digest)
            try:
                with directory_fd(path.parent) as parent:
                    info = _regular_at(parent, path.name)
            except OSError:
                continue
            entries += 1
            size += info.st_size
            physical = physical + info.st_blocks * 512 if physical is not None and hasattr(info, "st_blocks") else None
        return CacheStats(entries, size, physical)

    def rebuild_index(self) -> CacheStats:
        self._require_writable()
        self._ensure_maintenance_guard()
        for digest in self._object_digests():
            path = self._object(digest)
            with self._lock("content", digest):
                try:
                    with directory_fd(path.parent) as parent:
                        measured = _measure_at(parent, path.name)
                        if measured.content.sha256 == digest:
                            self._record_object(measured.content, measured.info)
                        else:
                            self._quarantine(parent, path.name, measured.identity)
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    if exc.errno not in _UNSAFE_PATH:
                        raise
        return self.usage()

    def _removal_basis(self, content: Content, guards: CopyLocks | None = None) -> tuple[CacheRemoval, _Measurement | None]:
        path = self._object(content.sha256)
        try:
            with directory_fd(path.parent) as parent:
                measured = _measure_at(parent, path.name)
        except FileNotFoundError:
            return CacheRemoval(content, False, (
                Diagnostic(ErrorCode.CONTENT_MISSING, "Cache object is missing"),
            )), None
        except OSError:
            return CacheRemoval(content, False, (
                Diagnostic(ErrorCode.CACHE_CORRUPT, "Cache object cannot be verified for removal"),
            )), None
        if measured.content != content:
            return CacheRemoval(content, False, (
                Diagnostic(ErrorCode.CACHE_CORRUPT, "Cache object does not match the requested content"),
            )), None
        if (
            measured.info.st_nlink != 1
            or self._active_references is None
            or self._active_references(content) is not False
        ):
            return CacheRemoval(content, False, (
                Diagnostic(ErrorCode.OWNERSHIP_UNKNOWN, "Cache object has active or unknown references"),
            )), None
        if self._recovery_paths is not None:
            for recovery_file in self._recovery_paths(content):
                recovery_file = Path(recovery_file).absolute()
                if not is_durable_recovery_path(recovery_file):
                    continue
                try:
                    with directory_fd(recovery_file.parent) as parent:
                        recovery = _measure_at(parent, recovery_file.name)
                except (OSError, ValueError):
                    continue
                if (
                    not recovery_file.is_relative_to(self.root)
                    and not os.path.samestat(recovery.info, measured.info)
                    and recovery.content == content
                    and (guards is None or guards.acquire(recovery_file, shared=True, expected=recovery.identity))
                ):
                    return CacheRemoval(content, True), measured
        return CacheRemoval(content, False, (
            Diagnostic(ErrorCode.LAST_KNOWN_COPY, "No independent verified copy was found"),
        )), None

    def plan_removal(self, contents: tuple[Content, ...]) -> CacheRemovalPlan:
        items = []
        physical: int | None = 0
        for content in dict.fromkeys(contents):
            if not self.writable:
                item = CacheRemoval(content, False, (
                    Diagnostic(ErrorCode.PERMISSION_DENIED, "Private cache writes are disabled"),
                ))
                measured = None
            else:
                item, measured = self._removal_basis(content)
            if measured is not None and getattr(measured.info, "st_blocks", None) != 0:
                physical = None
            items.append(item)
        return CacheRemovalPlan(tuple(items), physical)

    def remove(self, plan: CacheRemovalPlan) -> CacheStats:
        self._require_writable()
        if any(not item.safe for item in plan.items):
            raise _error(ErrorCode.LAST_KNOWN_COPY, "Cache removal plan includes protected objects")
        by_digest = {item.content.sha256: item.content for item in plan.items}
        if len(by_digest) != len(plan.items):
            raise _error(ErrorCode.INVALID_ARGUMENT, "Cache removal plan contains duplicate object keys")
        if not by_digest:
            return self.usage()
        with self._maintenance_lock(shared=False, create=True), ExitStack() as stack:
            for digest in sorted(by_digest):
                stack.enter_context(self._lock("content", digest))
            authorized = []
            guards = CopyLocks(stack)
            for content in by_digest.values():
                item, measured = self._removal_basis(content, guards)
                if not item.safe or measured is None:
                    raise OperationError(item.diagnostics[0])
                path = self._object(content.sha256)
                if not guards.acquire(path, shared=False, expected=measured.identity):
                    raise _error(ErrorCode.LAST_KNOWN_COPY, "The cache object is in use as a recovery copy")
                parent = stack.enter_context(directory_fd(path.parent))
                authorized.append((parent, path.name, measured.identity))
            with directory_fd(self.root / "quarantine", create=True) as quarantine:
                parked = []
                try:
                    for parent, name, identity in authorized:
                        current = _regular_at(parent, name)
                        if FileIdentity.from_stat(current) != identity:
                            raise OSError(errno.EAGAIN, "Cache removal object changed")
                        entry = _park_file(parent, name, quarantine, current)
                        parked.append((entry, entry.stat()))
                    if any(FileIdentity.from_stat(entry.stat()) != FileIdentity.from_stat(info)
                           for entry, info in parked):
                        raise OSError(errno.EAGAIN, "Isolated cache object changed")
                except OSError as exc:
                    for entry, _ in reversed(parked):
                        entry.restore()
                    raise _error(ErrorCode.PATH_CONFLICT, "Cache removal encountered a changed object") from exc
                for entry, _ in parked:
                    entry.delete()
                    _unlink(self._record(entry.name))
        return self.usage()


@dataclass(slots=True)
class _Writer:
    _cache: PrivateCache
    _query: StoreQuery
    _staging_path: Path
    _existing: LocatedContent | None
    _expected: Content | None
    _distribution: str | None
    _active: bool = True
    publication_identity: FileIdentity | None = None

    @property
    def staging_path(self) -> Path:
        return self._staging_path

    @property
    def existing(self) -> LocatedContent | None:
        return self._existing

    def _close(self) -> None:
        self._active = False

    def commit(self, content: Content) -> LocatedContent:
        if not self._active:
            raise _error(ErrorCode.TRANSACTION_CONFLICT, "Cache writer is closed")
        if self._expected is not None and content != self._expected:
            raise _error(ErrorCode.CONTENT_MISMATCH, "Cache commit does not match the expected content")
        if self.existing is not None:
            if self.existing.content != content:
                raise _error(ErrorCode.CONTENT_MISMATCH, "Cache commit does not match the verified object")
            return self.existing
        try:
            return self._commit(content)
        except FileNotFoundError as exc:
            raise _error(ErrorCode.CONTENT_MISSING, "Cache staging file is missing") from exc
        except OSError as exc:
            if exc.errno in _UNSAFE_PATH or exc.errno == errno.EEXIST:
                raise _error(ErrorCode.PATH_CONFLICT, "Cache publication encountered an unsafe path") from exc
            raise _error(ErrorCode.IO_ERROR, "Cache publication could not be completed") from exc

    def _commit(self, content: Content) -> LocatedContent:
        with ExitStack() as stack:
            if self._expected is None:
                stack.enter_context(self._cache._lock("content", content.sha256))
            location, self.publication_identity = self._cache._publish(self.staging_path, content, self._query)
            if self._distribution is not None:
                _write_record(self._cache._acquisition(self._distribution), content.to_dict())
            self._existing = location
        return location
