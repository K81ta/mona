"""Measure project inputs and stream files from their declared sources."""

import errno
import ftplib
import hashlib
import os
import re
import stat
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from urllib.parse import unquote, urlsplit

import httpx

from . import models
from .http import HTTP_TIMEOUT, RETRIES, RETRYABLE_STATUS, TRANSIENT_ERRORS, RetryPolicy
from .models import DataError, SpecError
from .providers import LocatedSource
from .providers.zenodo import ZenodoError
from .staging import StagedFile, stage_file
from .staging import at as _at

_CHUNK = 1024 * 1024
_TIMEOUT = 30


class _Cancelled(Exception):
    pass


class _ExistingSizeMismatch(DataError):
    def __init__(self, size, expected):
        expected_size, digest = expected
        super().__init__(
            f"Existing destination conflicts with expected bytes: expected size {expected_size} bytes "
            f"and SHA-256 {digest}, measured size {size} bytes"
        )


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

    fd = os.open(project, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        yield
    finally:
        os.close(fd)


def _open_directory(directory, name="."):
    path, dir_fd = _at(directory, name)
    if os.name == "nt":
        if not stat.S_ISDIR(path.lstat().st_mode):
            raise OSError(errno.ENOTDIR, "Not a directory", path)
        return path
    flags = getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW
    return os.open(path, flags, dir_fd=dir_fd)


def _close_directory(directory):
    if isinstance(directory, int):
        os.close(directory)


def _directory_identity(directory):
    info = os.fstat(directory) if isinstance(directory, int) else directory.stat()
    return info.st_dev, info.st_ino


def _directory_entry_identity(path, dir_fd):
    info = os.stat(path, dir_fd=dir_fd, follow_symlinks=False)
    if stat.S_ISDIR(info.st_mode):
        return info.st_dev, info.st_ino
    return None


def _remove_created_directories(created):
    for path, dir_fd, identity in reversed(created):
        try:
            if _directory_entry_identity(path, dir_fd) == identity:
                os.rmdir(path, dir_fd=dir_fd)
        except OSError:
            # A directory with another worker's files cannot be removed.
            # Preserve the original error if cleanup is no longer possible.
            pass


@contextmanager
def _walk_directories(project, directory, *, nearest=False, create=False):
    """Open the directory and track the last ancestor this walk did not create."""
    parts = directory.relative_to(project).parts
    current = _open_directory(project)
    created = []
    retained = []
    try:
        depth = 0
        existing = _directory_identity(current) if create else None
        current_was_created = False
        for level, part in enumerate(parts, start=1):
            created_identity = None
            try:
                child = _open_directory(current, part)
            except FileNotFoundError:
                if nearest:
                    break
                if not create:
                    raise
                path, dir_fd = _at(current, part)
                try:
                    os.mkdir(path, dir_fd=dir_fd)
                except FileExistsError:
                    pass
                else:
                    created_identity = _directory_entry_identity(path, dir_fd)
                    if created_identity is None:
                        raise DataError("Destination directory changed during publication")
                    created.append((path, dir_fd, created_identity))
                child = _open_directory(current, part)
            parent, current = current, child
            if current_was_created or created_identity is not None:
                # Pin new directories and their parents until publication or rollback.
                retained.append(parent)
            else:
                _close_directory(parent)
            current_was_created = created_identity is not None
            if current_was_created:
                if _directory_identity(current) != created_identity:
                    raise DataError("Destination directory changed during publication")
            else:
                depth = level
                if create:
                    existing = _directory_identity(current)
        if nearest:
            existing = _directory_identity(current)
        yield current, (depth, existing)
    except BaseException:
        _remove_created_directories(created)
        raise
    finally:
        _close_directory(current)
        for parent in reversed(retained):
            _close_directory(parent)


@contextmanager
def _directory(project, directory):
    """Open a directory below the project without following replacement symlinks."""
    with _walk_directories(project, directory) as (parent, _):
        yield parent


@contextmanager
def _open_regular(directory, name):
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    path, dir_fd = _at(directory, name)
    fd = os.open(path, flags, dir_fd=dir_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(errno.EINVAL, "Not a regular file", path)
        stream = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    with stream:
        yield stream, info.st_size


def _stat_regular(directory, name):
    path, dir_fd = _at(directory, name)
    if not stat.S_ISREG(os.stat(path, dir_fd=dir_fd, follow_symlinks=False).st_mode):
        raise OSError(errno.EINVAL, "Not a regular file", path)


class _Digests:
    def __init__(self, checksum=None):
        self.size = 0
        self.sha256 = hashlib.sha256()
        self.md5 = hashlib.md5(usedforsecurity=False) if (checksum or "").lower().startswith("md5:") else None

    def update(self, chunk):
        self.size += len(chunk)
        self.sha256.update(chunk)
        if self.md5 is not None:
            self.md5.update(chunk)

    @property
    def identity(self):
        return self.size, self.sha256.hexdigest()

    def transfer_checksum(self):
        digest = self.md5 if self.md5 is not None else self.sha256
        return f"{digest.name}:{digest.hexdigest()}"


def _read(directory, name, *, checksum=None, stop=None, expected=None):
    with _open_regular(directory, name) as (stream, size):
        if expected is not None and size != expected[0]:
            raise _ExistingSizeMismatch(size, expected)
        result = _Digests(checksum)
        while chunk := stream.read(_CHUNK):
            _ensure_running(stop)
            result.update(chunk)
    return result


def measure(project, out, *, checksum=None):
    """Measure a regular input and verify its declared checksum in the same read."""
    project = Path(project).resolve()
    return _measure_final(project, models.project_path(project, out), checksum=checksum)


def _measure_final(project, final, *, checksum=None, expected=None):
    with _directory(project, final.parent) as parent:
        measured = _read(parent, final.name, checksum=checksum, expected=expected)
    _verify_checksum(measured, checksum)
    return measured.identity


def _expected(record):
    return record["size_bytes"], record["sha256"]


def check(project, locked):
    """Return offline verification statuses in output path order."""
    project = Path(project).resolve()
    paths, statuses = {}, {}
    items = sorted(locked.items())
    for out, _ in items:
        try:
            paths[out] = models.project_path(project, out)
        except (FileNotFoundError, NotADirectoryError):
            statuses[out] = "missing"
        except (OSError, SpecError):
            statuses[out] = "unreadable"
    for first, second, _ in models.destination_collisions(paths):
        statuses[first] = statuses[second] = "unreadable"
    for out, path in paths.items():
        if out in statuses:
            continue
        expected = _expected(locked[out])
        try:
            identity = _measure_final(project, path, expected=expected)
        except (FileNotFoundError, NotADirectoryError):
            status = "missing"
        except _ExistingSizeMismatch:
            status = "mismatch"
        except OSError:
            status = "unreadable"
        else:
            status = "ok" if identity == expected else "mismatch"
        statuses[out] = status
    return [{"out": out, "status": statuses[out], "sha256": record["sha256"]} for out, record in items]


def _ensure_running(stop):
    if stop is not None and stop.is_set():
        raise _Cancelled


def _validate_url(url):
    try:
        parts = urlsplit(url)
        if (isinstance(url, str) and parts.scheme in {"http", "https", "ftp"} and parts.hostname
                and parts.port != 0 and parts.username is None and parts.password is None
                and not any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url)):
            return parts
    except (TypeError, ValueError):
        pass
    raise DataError("Retrieval failed: invalid transfer URL")


def _transfer_url(source, locate):
    if source["kind"] == "url":
        return LocatedSource(source["url"], checksum=source.get("checksum"))
    if locate is None:
        raise DataError("Retrieval failed: no locator for archive member")
    try:
        return locate(source)
    except ZenodoError:
        raise
    except (DataError, SpecError, OSError, httpx.HTTPError, httpx.InvalidURL):
        # Locator errors can contain temporary URLs.
        raise DataError("Retrieval failed: cannot locate the declared archive member") from None


class _RestartHTTP(Exception):
    """The staged representation cannot be used for another range request."""


def _http_client(retry, stop):
    def prepare(request):
        retry.wait(request.url.host)
        _ensure_running(stop)

    return httpx.Client(follow_redirects=True, timeout=HTTP_TIMEOUT, event_hooks={"request": [prepare]})


def _http_representation(response):
    etag = response.headers.get("ETag", "").strip()
    # A strong ETag is one quoted opaque value, with no weak-validator prefix.
    validator = etag if re.fullmatch(r'"[\x21\x23-\x7e\x80-\xff]*"', etag) else None
    encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
    return validator, encoding, response.url


def _http_content_length(response):
    raw = response.headers.get("Content-Length")
    if raw is None:
        return None
    if re.fullmatch(r"[0-9]+", raw):
        return int(raw)
    raise ValueError("Invalid Content-Length")


def _http_range(response, offset, total, representation):
    content_range = response.headers.get("Content-Range", "")
    match = re.fullmatch(r"bytes ([0-9]+)-([0-9]+)/([0-9]+)", content_range)
    if match and _http_representation(response) == representation:
        try:
            start, end, length = map(int, match.groups())
            content_length = _http_content_length(response)
        except ValueError:
            pass
        else:
            if (start == offset and start <= end < length
                    and (total is None or total == length)
                    and (content_length is None or content_length == end - start + 1)):
                return end + 1, length
    raise _RestartHTTP("Invalid HTTP range response")


def _http(url, receive, reset, *, stop, retry):
    offset, total, representation = 0, None, None
    failures = 0
    with _http_client(retry, stop) as client:
        while True:
            _ensure_running(stop)
            headers = {"Accept-Encoding": "identity"}
            if offset and representation[0] is not None:
                headers.update(Range=f"bytes={offset}-", **{"If-Range": representation[0]})
            elif offset:
                reset()
                offset = 0
            partial = False
            delay = None
            try:
                with client.stream("GET", url, headers=headers) as response:
                    status = response.status_code
                    if status in RETRYABLE_STATUS:
                        problem = f"HTTP status {status}"
                        delay = retry.delay(failures, response)
                    else:
                        if status == 206 and "Range" in headers:
                            limit, total = _http_range(response, offset, total, representation)
                            partial = True
                        elif status == 200:
                            if offset:
                                reset()
                                offset = 0
                            representation = _http_representation(response)
                            try:
                                limit = total = _http_content_length(response)
                            except ValueError:
                                raise DataError("Retrieval failed: invalid HTTP Content-Length") from None
                        elif status == 416 and "Range" in headers:
                            raise _RestartHTTP("HTTP status 416")
                        else:
                            raise DataError(f"Retrieval failed: HTTP status {status}")

                        for chunk in response.iter_raw():
                            offset += len(chunk)
                            if partial and offset > limit:
                                raise _RestartHTTP("Oversized HTTP range response")
                            receive(chunk)
                        if limit is not None and offset != limit:
                            if partial:
                                raise _RestartHTTP("Truncated HTTP range response")
                            raise httpx.RemoteProtocolError("Incomplete HTTP response")
                        if total is None or offset == total:
                            return
                        # A valid slice advances the offset and preserves the retry budget.
                        continue
            except _RestartHTTP as exc:
                reset()
                offset = 0
                problem = str(exc)
            except TRANSIENT_ERRORS as exc:
                problem = f"HTTP {type(exc).__name__}"
            except (httpx.HTTPError, httpx.InvalidURL, httpx.StreamError) as exc:
                raise DataError(f"Retrieval failed: HTTP {type(exc).__name__}") from None
            if failures == RETRIES:
                raise DataError(f"Retrieval failed: {problem}")
            retry.pause(retry.delay(failures) if delay is None else delay)
            failures += 1


def _ftp(parts, receive):
    path = unquote(parts.path, errors="strict")
    if not path or path.endswith("/") or any(ord(c) < 32 or ord(c) == 127 for c in path):
        raise DataError("Retrieval failed: invalid FTP file path")
    try:
        with ftplib.FTP(timeout=_TIMEOUT) as connection:
            connection.connect(parts.hostname, parts.port or 21)
            connection.login()
            connection.retrbinary(f"RETR {path}", receive, blocksize=_CHUNK)
    except ftplib.all_errors as exc:
        raise DataError(f"Retrieval failed: FTP {type(exc).__name__}") from None


def _retrieve(source, locate, stop, *, expected, retry, stream=None, checksum=None):
    _ensure_running(stop)
    location = _transfer_url(source, locate)
    parts = _validate_url(location.url)
    size = location.size_bytes if expected is None else None
    if size is not None and (type(size) is not int or size < 0):
        raise DataError("Retrieval failed: invalid transfer size")
    if expected is None:
        checksum = location.checksum
    if checksum is not None:
        try:
            checksum = models.normalize_checksum(checksum, "transfer")
        except SpecError:
            raise DataError("Retrieval failed: invalid transfer checksum") from None
    measured = _Digests(checksum)

    def receive(chunk):
        _ensure_running(stop)
        if stream is not None:
            try:
                stream.write(chunk)
            except OSError as exc:
                raise DataError(f"Cannot write temporary data: {exc.strerror}") from exc
        measured.update(chunk)

    def reset():
        nonlocal measured
        if stream is not None:
            stream.seek(0)
            stream.truncate()
        measured = _Digests(checksum)

    if parts.scheme == "ftp":
        try:
            _ftp(parts, receive)
        except UnicodeError:
            raise DataError("Retrieval failed: invalid FTP file path encoding") from None
    else:
        _http(location.url, receive, reset, stop=stop, retry=retry)
    _ensure_running(stop)
    if expected is not None:
        _verify_identity(measured, expected)
    elif size is not None and measured.size != size:
        raise DataError(f"Transfer size mismatch: expected {size} bytes, measured {measured.size} bytes")
    _verify_checksum(measured, checksum, transfer=True)
    return measured.identity


def verify(source, record, *, locate, retry):
    """Verify a remote source against a lock record without writing data."""
    checksum = source.get("checksum") if source["kind"] == "url" else None
    _retrieve(source, locate, None, expected=_expected(record), retry=retry, checksum=checksum)


def _verify_identity(measured, expected, *, existing=False):
    if measured.identity != expected:
        expected_size, expected_sha = expected
        size, sha256 = measured.identity
        prefix = "Existing destination conflicts with expected bytes" if existing else "Source mismatch"
        raise DataError(
            f"{prefix}: expected size {expected_size} bytes and SHA-256 {expected_sha}, "
            f"measured size {size} bytes and SHA-256 {sha256}"
        )


def _verify_checksum(measured, checksum, *, transfer=False):
    if checksum is not None and (actual := measured.transfer_checksum()) != checksum.lower():
        prefix = "Transfer checksum mismatch" if transfer else "Checksum mismatch"
        raise DataError(f"{prefix}: expected {checksum}, measured {actual}")


def _stage(directory):
    return stage_file(directory, models.DATA_STAGE_PREFIX)


@dataclass(frozen=True)
class _DestinationStage:
    file: StagedFile
    ancestor: tuple[int, tuple[int, int]]

    @property
    def stream(self):
        return self.file.stream


@contextmanager
def _stage_destination(project, final):
    # Wait for verification before creating missing destination directories.
    with _walk_directories(project, final.parent, nearest=True) as (parent, ancestor), _stage(parent) as staged:
        yield _DestinationStage(staged, ancestor)


@contextmanager
def _publication_stage(parent, inherited_from, stage, stop):
    if inherited_from == stage.ancestor:
        yield stage.file
        return
    # A different parent may have different creation permissions or be on a different filesystem.
    with _stage(parent) as replacement:
        stage.stream.seek(0)
        while chunk := stage.stream.read(_CHUNK):
            _ensure_running(stop)
            replacement.stream.write(chunk)
        yield replacement


def _link(source, source_parent, target, target_parent):
    src, source_fd = _at(source_parent, source)
    dst, target_fd = _at(target_parent, target)
    if source_fd is None:
        os.link(src, dst)
    else:
        os.link(src, dst, src_dir_fd=source_fd, dst_dir_fd=target_fd, follow_symlinks=False)


@dataclass(frozen=True)
class _FileResult:
    identity: tuple[int, str]
    published: bool = False


def _publish(project, out, final, stage, identity, stop):
    _ensure_running(stop)
    if models.project_path(project, out) != final:
        raise DataError("Destination path changed during transfer")
    with (_walk_directories(project, final.parent, create=True) as (parent, inherited_from),
          _publication_stage(parent, inherited_from, stage, stop) as staged):
        _ensure_running(stop)
        staged.finish()
        try:
            _link(staged.name, staged.directory, final.name, parent)
        except FileExistsError:
            existing = _read(parent, final.name, stop=stop)
            _verify_identity(existing, identity, existing=True)
            return _FileResult(existing.identity)
    return _FileResult(identity, published=True)


def _require_local(project, final):
    try:
        with _directory(project, final.parent) as parent:
            _stat_regular(parent, final.name)
    except FileNotFoundError:
        raise DataError("Missing local input: supply the file at this path") from None


def _inspect(project, final, source, expected, stop, *, allow_missing_local=False):
    try:
        with _directory(project, final.parent) as parent:
            checksum = source.get("checksum") if expected is None else None
            measured = _read(parent, final.name, checksum=checksum, stop=stop, expected=expected)
            if expected is not None:
                _verify_identity(measured, expected, existing=True)
            _verify_checksum(measured, checksum)
            return _FileResult(measured.identity)
    except FileNotFoundError:
        if source["kind"] == "local" and not allow_missing_local:
            raise DataError("Missing local input: supply the file at this path") from None
        return None


def _download(project, out, final, source, expected, locate, stop, retry):
    if models.project_path(project, out) != final:
        raise DataError("Destination path changed before transfer")
    with _stage_destination(project, final) as stage:
        identity = _retrieve(source, locate, stop, expected=expected, stream=stage.stream, retry=retry)
        return _publish(project, out, final, stage, identity, stop)


def _restore_source(root, out):
    try:
        source = models.project_path(root, out)
        if not source.is_relative_to(root):
            raise DataError("Restore source escaped the directory")
        with _directory(root, source.parent) as parent:
            _stat_regular(parent, source.name)
    except (OSError, SpecError) as exc:
        raise DataError(f"Cannot use restore source: {exc}") from exc
    return source


def _restore(project, out, final, root, source, expected, stop):
    if models.project_path(project, out) != final:
        raise DataError("Destination path changed before transfer")
    with (
        _directory(root, source.parent) as parent,
        _open_regular(parent, source.name) as (stream, _),
        _stage_destination(project, final) as stage,
    ):
        measured = _Digests()
        while chunk := stream.read(_CHUNK):
            _ensure_running(stop)
            stage.stream.write(chunk)
            measured.update(chunk)
        _verify_identity(measured, expected)
        return _publish(project, out, final, stage, measured.identity, stop)


def _parallel(items, action, jobs, retry):
    if jobs < 1:
        raise SpecError("jobs must be positive")
    stop = Event()

    def run(out, value):
        _ensure_running(stop)
        try:
            return action(out, value, stop), None
        except (DataError, OSError, SpecError) as exc:
            return None, f"{out}: {exc}"

    if jobs == 1 or len(items) < 2:
        results = [run(out, value) for out, value in items]
    else:
        with ThreadPoolExecutor(max_workers=min(jobs, len(items))) as pool:
            futures = []
            try:
                for out, value in items:
                    futures.append(pool.submit(run, out, value))
                for future in as_completed(futures):
                    future.result()
            except BaseException:
                stop.set()
                retry.cancel()
                for future in futures:
                    future.cancel()
                raise
            results = [future.result() for future in futures]
    if errors := [error for _, error in results if error is not None]:
        raise DataError("\n".join(errors))
    return {out: result for (out, _), (result, _) in zip(items, results, strict=True)}


def sync(project, entries, *, locate, jobs=4, retry=None, expected=None, carried=(), from_dir=None):
    """Verify or measure selected entries, then retrieve or restore missing files."""
    project = Path(project).resolve()
    items = sorted(entries.items())
    paths = models.validate_destinations(sorted(entries.keys() | set(carried)), project=project)
    digests = {out: _expected(record) for out, record in (expected or {}).items()}
    if retry is None:
        retry = RetryPolicy()

    def inspect(out, source, stop):
        return _inspect(project, paths[out], source, digests.get(out), stop, allow_missing_local=from_dir is not None)

    def download(out, source, stop):
        return _download(project, out, paths[out], source, digests.get(out), locate, stop, retry)

    if from_dir is None:
        local = [(out, source) for out, source in items if source["kind"] == "local"]
        _parallel(local, lambda out, _source, _stop: _require_local(project, paths[out]), jobs, retry)
    present = _parallel(items, inspect, jobs, retry)
    missing = [(out, source) for out, source in items if present[out] is None]
    acquired = {}
    if from_dir is None:
        acquired = _parallel(missing, download, jobs, retry)
    elif missing:
        try:
            root = Path(from_dir).resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise DataError(f"Cannot open restore directory {from_dir}: {exc}") from exc
        if not root.is_dir():
            raise DataError(f"Restore source is not a directory: {from_dir}")
        sources = _parallel(missing, lambda out, _source, _stop: _restore_source(root, out), jobs, retry)

        def restore(out, source, stop):
            return _restore(project, out, paths[out], root, source, digests[out], stop)

        acquired = _parallel(list(sources.items()), restore, jobs, retry)
    records = {}
    rows = []
    for out, _ in items:
        result = present[out] or acquired[out]
        size, digest = result.identity
        records[out] = {"size_bytes": size, "sha256": digest}
        status = "present"
        if result.published:
            status = "restored" if out in digests else "fetched"
        rows.append({"out": out, "status": status})
    return records, rows
