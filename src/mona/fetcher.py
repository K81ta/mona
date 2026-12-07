"""Measure project inputs and stream files from their declared sources."""

import errno
import ftplib
import hashlib
import os
import re
import secrets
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


@contextmanager
def _directory(project, directory, *, create=False, nearest=False):
    """Open a directory below the project without following replacement symlinks."""
    parts = directory.relative_to(project).parts
    if os.name == "nt":
        current = project
        for part in parts:
            child = current / part
            if create:
                child.mkdir(exist_ok=True)
            try:
                mode = child.lstat().st_mode
            except FileNotFoundError:
                if nearest:
                    break
                raise
            if not stat.S_ISDIR(mode):
                raise OSError(errno.ENOTDIR, "Not a directory", child)
            current = child
        yield current
        return

    flags = getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(project, flags)
    try:
        for part in parts:
            try:
                child = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                if nearest:
                    break
                if not create:
                    raise
                try:
                    os.mkdir(part, dir_fd=fd)
                except FileExistsError:
                    pass
                child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _at(directory, name):
    return (name, directory) if isinstance(directory, int) else (directory / name, None)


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
                if partial:
                    reset()
                    offset = 0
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


def _retrieve(source, locate, stop, *, expected, stream, retry):
    _ensure_running(stop)
    location = _transfer_url(source, locate)
    parts = _validate_url(location.url)
    size = location.size_bytes if expected is None else None
    if size is not None and (type(size) is not int or size < 0):
        raise DataError("Retrieval failed: invalid transfer size")
    checksum = location.checksum if expected is None else None
    if checksum is not None:
        try:
            checksum = models.normalize_checksum(checksum, "transfer")
        except SpecError:
            raise DataError("Retrieval failed: invalid transfer checksum") from None
    measured = _Digests(checksum)

    def receive(chunk):
        _ensure_running(stop)
        try:
            stream.write(chunk)
        except OSError as exc:
            raise DataError(f"Cannot write temporary data: {exc.strerror}") from exc
        measured.update(chunk)

    def reset():
        nonlocal measured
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
    else:
        if size is not None and measured.size != size:
            raise DataError(f"Transfer size mismatch: expected {size} bytes, measured {measured.size} bytes")
        _verify_checksum(measured, checksum, transfer=True)
    return measured.identity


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


@contextmanager
def _stage(directory):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    while True:
        name = models.DATA_STAGE_PREFIX + secrets.token_hex(16)
        path, dir_fd = _at(directory, name)
        try:
            fd = os.open(path, flags, 0o600, dir_fd=dir_fd)
        except FileExistsError:
            continue
        break
    try:
        with os.fdopen(fd, "wb") as stream:
            yield name, stream
    finally:
        os.unlink(path, dir_fd=dir_fd)


def _link(source, source_parent, target, target_parent):
    src, source_fd = _at(source_parent, source)
    dst, target_fd = _at(target_parent, target)
    if source_fd is None:
        os.link(src, dst)
    else:
        os.link(src, dst, src_dir_fd=source_fd, dst_dir_fd=target_fd, follow_symlinks=False)


@dataclass(frozen=True)
class _FileResult:
    identity: tuple[int, str] | None = None
    published: bool = False


def _publish(project, out, final, stage, staging_parent, identity, stop):
    if models.project_path(project, out) != final:
        raise DataError("Destination path changed during transfer")
    with _directory(project, final.parent, create=True) as parent:
        _ensure_running(stop)
        try:
            _link(stage, staging_parent, final.name, parent)
        except FileExistsError:
            existing = _read(parent, final.name, stop=stop)
            _verify_identity(existing, identity, existing=True)
            return _FileResult(existing.identity)
    return _FileResult(identity, published=True)


def _inspect(project, final, source, expected, stop, *, measure):
    try:
        with _directory(project, final.parent) as parent:
            if expected is None and not measure:
                _stat_regular(parent, final.name)
                return _FileResult()
            checksum = source.get("checksum") if measure else None
            measured = _read(parent, final.name, checksum=checksum, stop=stop, expected=expected)
            if expected is not None:
                _verify_identity(measured, expected, existing=True)
            _verify_checksum(measured, checksum)
            return _FileResult(measured.identity)
    except FileNotFoundError:
        if source["kind"] == "local":
            raise DataError("Missing local input: supply the file at this path") from None
        return None


def _download(project, out, final, source, expected, locate, stop, retry):
    if models.project_path(project, out) != final:
        raise DataError("Destination path changed before transfer")
    # Stage in the deepest existing destination directory. For nested missing
    # directories, wait for a verified transfer before creating the rest.
    with _directory(project, final.parent, nearest=True) as parent, _stage(parent) as (stage, stream):
        identity = _retrieve(source, locate, stop, expected=expected, stream=stream, retry=retry)
        stream.close()
        _ensure_running(stop)
        return _publish(project, out, final, stage, parent, identity, stop)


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


def _transfer(project, entries, *, locate, jobs, retry, locked=None, measure=False):
    project = Path(project).resolve()
    items = sorted(entries.items())
    paths = models.validate_destinations(entries, project=project)
    if retry is None:
        retry = RetryPolicy()

    def expected(out):
        return _expected(locked[out]) if locked is not None else None

    def inspect(out, source, stop):
        return _inspect(project, paths[out], source, expected(out), stop, measure=measure)

    def download(out, source, stop):
        return _download(project, out, paths[out], source, expected(out), locate, stop, retry)

    if measure:
        local = [(out, source) for out, source in items if source["kind"] == "local"]
        _parallel(local, lambda out, source, stop: _inspect(
            project, paths[out], source, None, stop, measure=False,
        ), jobs, retry)
    present = _parallel(items, inspect, jobs, retry)
    missing = [(out, source) for out, source in items if present[out] is None]
    downloaded = _parallel(missing, download, jobs, retry)
    return {out: present[out] or downloaded[out] for out, _ in items}


def _transfer_rows(results, status):
    return [{"out": out, "status": status if result.published else "present"}
            for out, result in results.items()]


def fetch(project, entries, *, locate, jobs=4, retry=None):
    """Fetch missing remote inputs without reading files present at preflight."""
    return _transfer_rows(_transfer(project, entries, locate=locate, jobs=jobs, retry=retry), "fetched")


def restore(project, records, *, locate, jobs=4, retry=None):
    """Reuse or restore files matching the selected locked records."""
    entries = {out: record["source"] for out, record in records.items()}
    return _transfer_rows(
        _transfer(project, entries, locate=locate, jobs=jobs, retry=retry, locked=records), "restored",
    )


def lock_fetch(project, entries, *, locate, jobs=4, retry=None):
    """Measure existing inputs and acquire missing remote inputs in one pass."""
    results = _transfer(project, entries, locate=locate, jobs=jobs, retry=retry, measure=True)
    records = {}
    for out, result in results.items():
        size, digest = result.identity
        records[out] = {"size_bytes": size, "sha256": digest}
    return records
