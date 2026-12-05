"""Measure, check, and restore the bytes at declared input paths."""

import errno
import ftplib
import hashlib
import os
import secrets
import stat
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from pathlib import Path
from threading import Event
from urllib.parse import unquote, urlsplit

import httpx

from . import models
from .models import DataError, SpecError

_CHUNK = 1024 * 1024
_TIMEOUT = 30


class _Cancelled(Exception):
    pass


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
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "Not a regular file", path)
        stream = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    with stream:
        yield stream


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


def _read(directory, name, *, checksum=None, stop=None, hash_bytes=True):
    result = _Digests(checksum)
    with _open_regular(directory, name) as stream:
        if hash_bytes:
            while chunk := stream.read(_CHUNK):
                _ensure_running(stop)
                result.update(chunk)
    return result


def measure(project, out):
    """Return the byte count and SHA-256 of a regular project input."""
    project = Path(project).resolve()
    return _measure_final(project, models.project_path(project, out))


def _measure_final(project, final):
    with _directory(project, final.parent) as parent:
        return _read(parent, final.name).identity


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
        try:
            identity = _measure_final(project, path)
        except (FileNotFoundError, NotADirectoryError):
            status = "missing"
        except OSError:
            status = "unreadable"
        else:
            status = "ok" if identity == _expected(locked[out]) else "mismatch"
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
        return source["url"]
    if locate is None:
        raise DataError("Retrieval failed: no locator for archive member")
    try:
        return locate(source)
    except (DataError, SpecError, OSError, httpx.HTTPError, httpx.InvalidURL):
        # Locator errors can contain temporary URLs.
        raise DataError("Retrieval failed: cannot locate the declared archive member") from None


def _http(url, receive):
    try:
        with httpx.stream("GET", url, headers={"Accept-Encoding": "identity"},
                          follow_redirects=True, timeout=_TIMEOUT) as response:
            if response.status_code != 200:
                raise DataError(f"Retrieval failed: HTTP status {response.status_code}")
            for chunk in response.iter_raw():
                receive(chunk)
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        raise DataError(f"Retrieval failed: HTTP {type(exc).__name__}") from None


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


def _retrieve(source, locate, stop, *, checksum=None, write=None):
    _ensure_running(stop)
    url = _transfer_url(source, locate)
    parts = _validate_url(url)
    measured = _Digests(checksum)

    def receive(chunk):
        _ensure_running(stop)
        if write is not None:
            try:
                write(chunk)
            except OSError as exc:
                raise DataError(f"Cannot write temporary data: {exc.strerror}") from exc
        measured.update(chunk)

    if parts.scheme == "ftp":
        try:
            _ftp(parts, receive)
        except UnicodeError:
            raise DataError("Retrieval failed: invalid FTP file path encoding") from None
    else:
        _http(url, receive)
    _ensure_running(stop)
    return measured


def _verify(measured, expected, checksum, *, existing=False):
    if expected is not None and measured.identity != expected:
        expected_size, expected_sha = expected
        size, sha256 = measured.identity
        prefix = "Existing destination conflicts with expected bytes" if existing else "Source mismatch"
        raise DataError(
            f"{prefix}: expected size {expected_size} bytes and SHA-256 {expected_sha}, "
            f"measured size {size} bytes and SHA-256 {sha256}"
        )
    if checksum is not None and (actual := measured.transfer_checksum()) != checksum.lower():
        prefix = "Existing destination checksum mismatch" if existing else "Transfer checksum mismatch"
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


def _publish(project, out, final, stage, staging_parent, identity, checksum, stop):
    if models.project_path(project, out) != final:
        raise DataError("Destination path changed during installation")
    with _directory(project, final.parent, create=True) as parent:
        try:
            _link(stage, staging_parent, final.name, parent)
        except FileExistsError:
            measured = _read(parent, final.name, checksum=checksum, stop=stop)
            _verify(measured, identity, checksum, existing=True)


def _install_one(project, out, source, record, locate, stop, verify_source):
    expected = _expected(record) if record is not None else None
    checksum = source.get("checksum") if record is None else None
    if verify_source:
        _verify(_retrieve(record["source"], locate, stop), expected, checksum)
        return

    _ensure_running(stop)
    final = models.project_path(project, out)
    try:
        with _directory(project, final.parent) as parent:
            measured = _read(parent, final.name, checksum=checksum, stop=stop,
                             hash_bytes=expected is not None or checksum is not None)
    except FileNotFoundError:
        if source["kind"] == "local":
            raise DataError("Missing local input: supply the file at this path") from None
    else:
        _verify(measured, expected, checksum, existing=True)
        return

    # Stage in the deepest existing destination directory. For nested missing
    # directories, wait for a verified transfer before creating the rest.
    with _directory(project, final.parent, nearest=True) as parent, _stage(parent) as (stage, stream):
        measured = _retrieve(source, locate, stop, checksum=checksum, write=stream.write)
        _verify(measured, expected, checksum)
        stream.close()
        _ensure_running(stop)
        _publish(project, out, final, stage, parent, measured.identity, checksum, stop)


def install(project, entries, locked, *, locate, verify_source=False, jobs=4):
    """Verify and install the selected entries or stream their locked sources."""
    project = Path(project).resolve()
    if jobs < 1:
        raise SpecError("jobs must be positive")
    items = sorted(entries.items())
    stop = Event()

    if verify_source:
        errors = []
        for out, source in items:
            record = locked.get(out)
            if record is None or record["source"] != source:
                errors.append(f"{out}: source verification requires a matching lock record")
            elif source["kind"] == "local":
                errors.append(f"{out}: local input has no remote source to verify")
        if errors:
            raise DataError("\n".join(errors))

    def run(out, source):
        try:
            _install_one(project, out, source, locked.get(out), locate, stop, verify_source)
        except (DataError, OSError, SpecError) as exc:
            return f"{out}: {exc}"
        return None

    if jobs == 1 or len(items) < 2:
        failures = [run(out, source) for out, source in items]
    else:
        with ThreadPoolExecutor(max_workers=min(jobs, len(items))) as pool:
            futures = []
            try:
                futures = [pool.submit(run, out, source) for out, source in items]
                for future in as_completed(futures):
                    future.result()
            except BaseException:
                stop.set()
                for future in futures:
                    future.cancel()
                raise
            failures = [future.result() for future in futures]
    if errors := [failure for failure in failures if failure is not None]:
        raise DataError("\n".join(errors))
