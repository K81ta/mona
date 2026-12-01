"""Verify and publish distribution bytes without replacing an existing file."""

import errno
import hashlib
import json
import os
import secrets
import shutil
import signal
import stat
import subprocess
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from urllib.parse import urlsplit

import httpx

from . import models
from .models import DataError, SpecError

_CHUNK = 1024 * 1024
_WORK = ".mona"
# aria2 reports local disk, path, and control-file failures with these codes.
_LOCAL_FAILURES = frozenset(range(9, 19)) | {28}


class _Mismatch(DataError):
    pass


class _Cancelled(Exception):
    pass


class _TransportError(DataError):
    def __init__(self, code, path):
        self.code = code
        self.renewable = code > 0 and code not in _LOCAL_FAILURES
        kind = "Local aria2c failure" if code in _LOCAL_FAILURES else "Transfer failed"
        super().__init__(f"{kind} for {path} (aria2c status {code})")


def _key(value):
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


@contextmanager
def _open_regular(path, *, dir_fd=None):
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags) if dir_fd is None else os.open(path, flags, dir_fd=dir_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "Not a regular file", path)
        stream = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    with stream:
        yield stream


def _measure(path, checksum=None, *, bsd_sum=False, dir_fd=None, stop=None):
    """Read a regular file once and calculate the requested digest and size."""
    digest = hashlib.md5(usedforsecurity=False) if (checksum or "").startswith("md5:") else hashlib.sha256()
    bsd, size = 0, 0
    with _open_regular(path, dir_fd=dir_fd) as stream:
        while True:
            if stop is not None and stop.is_set():
                raise _Cancelled
            chunk = stream.read(_CHUNK)
            if not chunk:
                break
            size += len(chunk)
            digest.update(chunk)
            if bsd_sum:
                for byte in chunk:
                    bsd = (((bsd >> 1) | ((bsd & 1) << 15)) + byte) & 0xFFFF
    return f"{digest.name}:{digest.hexdigest()}", size, (bsd, (size + 1023) // 1024)


def local_identity(project, path):
    checksum, size, _ = _measure(models.project_path(project, path))
    return {"path": path, "size_bytes": size, "checksum": checksum}


def _verify(path, file, *, stop=None):
    expected = file.get("checksum")
    upstream_bsd = file.get("bsd_sum") if expected is None else None
    digest, size, bsd = _measure(path, expected, bsd_sum=upstream_bsd is not None, stop=stop)
    relative = file["path"]
    if expected is not None:
        if digest != expected:
            raise _Mismatch(f"Checksum mismatch for {relative}: expected {expected}, actual {digest}")
    else:
        if "size_bytes" in file and size != file["size_bytes"]:
            raise _Mismatch(f"Size mismatch for {relative}: expected {file['size_bytes']}, actual {size}")
        if upstream_bsd is not None and bsd != tuple(upstream_bsd):
            raise _Mismatch(f"BSD sum mismatch for {relative}: expected {tuple(upstream_bsd)}, actual {bsd}")
    return digest


def _control(archive):
    return archive.with_name(archive.name + ".aria2")


def _present(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode):
        raise OSError(errno.EINVAL, "Not a regular staging file", path)
    return True


def _discard(archive):
    _control(archive).unlink(missing_ok=True)
    archive.unlink(missing_ok=True)


def _workdir(project):
    work = project / _WORK
    work.mkdir(mode=0o700, exist_ok=True)
    if not stat.S_ISDIR(work.lstat().st_mode):
        raise OSError(errno.ENOTDIR, "Unsafe staging directory", work)
    return work


def _archive(work, name, dataset, file, checksum=None):
    # Transfer locations never enter the key for archive records. Pinning changes
    # only the checksum, so an ordinary retry can find a completed first use.
    if dataset["category"] == "url":
        source = dataset["spec"]["url"]
    else:
        source = (dataset.get("resolved"), file.get("archive"), file.get("run"), file["member"])
    key = _key((name, dataset["category"], source, file["path"], checksum))
    return work / (key + ".download")


def _cached(archive, file, stop):
    present = _present(archive)
    checkpoint = _present(_control(archive))
    if checkpoint and not present:
        _control(archive).unlink()
    if not present or checkpoint:
        return False
    try:
        _verify(archive, file, stop=stop)
    except _Mismatch:
        _discard(archive)
        return False
    return True


def _valid_url(url, relative):
    try:
        if isinstance(url, str):
            parsed = urlsplit(url)
            if (parsed.scheme in {"http", "https", "ftp"} and parsed.hostname
                    and parsed.username is None and parsed.password is None
                    and not any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url)):
                return url
    except ValueError:
        pass
    raise DataError(f"Invalid transfer URL for {relative}")


def _download(url, archive, file, stop):
    """Use one aria2 process per member to distinguish completion from errors."""
    relative = file["path"]
    url = _valid_url(url, relative)
    if stop.is_set():
        raise _Cancelled
    resume = "true" if file.get("checksum") else "false"
    args = [
        "aria2c",
        "--no-conf=true",
        "--input-file=-",
        f"--dir={archive.parent}",
        "--max-concurrent-downloads=1",
        "--max-connection-per-server=2",
        "--split=2",
        f"--continue={resume}",
        "--always-resume=false",
        "--file-allocation=none",
        "--auto-file-renaming=false",
        "--follow-torrent=false",
        "--follow-metalink=false",
        "--http-accept-gzip=false",
        "--max-tries=5",
        "--retry-wait=1",
        f"--stop-with-process={os.getpid()}",
    ]
    try:
        process = subprocess.Popen(
            args, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=os.name != "nt",
        )
    except FileNotFoundError as exc:
        raise DataError("aria2c executable was not found") from exc
    # Send signed URLs through a private pipe, not through argv, logs, or a file.
    payload = f"{url}\n  out={archive.name}\n".encode()
    with process:
        while True:
            try:
                process.communicate(input=payload, timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                payload = None
                if stop.is_set():
                    process.terminate()
                    try:
                        process.communicate(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.communicate()
                    raise _Cancelled
    if process.returncode in {-signal.SIGINT, 130}:
        raise KeyboardInterrupt
    if process.returncode:
        raise _TransportError(process.returncode, relative)


def _locate(locate, resolved, spec, file):
    if locate is None:
        raise DataError(f"No transfer locator for {file['path']}")
    try:
        return _valid_url(locate(resolved, spec, file), file["path"])
    except (DataError, httpx.HTTPError) as exc:
        # Provider failures can contain an expiring URL. No URL is necessary
        # to diagnose inability to locate this locked member.
        raise DataError(f"Cannot locate locked archive member for {file['path']}") from exc


def _acquire(name, dataset, file, project, locate, stop):
    if stop.is_set():
        raise _Cancelled
    relative = file["path"]
    expected = file.get("checksum")
    category = dataset["category"]
    final = models.project_path(project, relative)
    if expected is not None:
        try:
            digest, _, _ = _measure(final, expected, stop=stop)
        except FileNotFoundError:
            if category == "local":
                raise DataError(f"Missing local input: {relative}") from None
        else:
            if digest != expected:
                if category == "local":
                    raise _Mismatch(f"Checksum mismatch for {relative}: expected {expected}, actual {digest}")
                raise _conflict(relative, expected, digest)
            return None

    work = _workdir(project)
    archive = _archive(work, name, dataset, file, expected)
    if expected is None:
        # A partial or formerly verified first-use download cannot supply a
        # new pin, even if the apparent byte count matches the source metadata.
        _discard(archive)
    else:
        first_use = _archive(work, name, dataset, file)
        if _cached(first_use, file, stop):
            return first_use, final, expected
        if _cached(archive, file, stop):
            return archive, final, expected

    spec, resolved = dataset["spec"], dataset.get("resolved", {})
    locator = category in {"reference", "reads"} and file.get("member") and (
        file.get("run") or resolved.get("provider")
    )
    if category == "url":
        url = spec["url"]
    else:
        url = file.get("url") or _locate(locate, resolved, spec, file)
    try:
        _download(url, archive, file, stop)
    except _TransportError as first:
        if first.code == 10:  # Discard incompatible aria2 control data.
            _discard(archive)
        if not first.renewable or not locator or locate is None:
            raise
        if stop.is_set():
            raise _Cancelled
        if expected is not None and _cached(archive, file, stop):
            return archive, final, expected
        try:
            url = _locate(locate, resolved, spec, file)
            if expected is None:
                _discard(archive)
            _download(url, archive, file, stop)
        except _TransportError as second:
            if second.code == 10:
                _discard(archive)
            raise DataError(f"{second} after renewing the locked transfer URL") from second
        except DataError as exc:
            raise DataError(f"{first}; {exc}") from exc

    if not _present(archive) or _present(_control(archive)):
        raise DataError(f"Incomplete transfer for {relative}")
    try:
        digest = _verify(archive, file, stop=stop)
    except _Mismatch:
        _discard(archive)
        raise
    return archive, final, digest


def _conflict(relative, expected, actual):
    return DataError(f"Existing destination conflicts with {relative}: expected {expected}, actual {actual}")


@contextmanager
def _publication_parent(project, final):
    """Create the destination's parents without following replacement symlinks."""
    if os.link not in os.supports_dir_fd or not hasattr(os, "O_NOFOLLOW"):
        final.parent.mkdir(parents=True, exist_ok=True)
        yield None
        return
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(project, flags)
    try:
        for component in final.relative_to(project).parts[:-1]:
            try:
                os.mkdir(component, dir_fd=parent)
            except FileExistsError:
                pass
            child = os.open(component, flags, dir_fd=parent)
            os.close(parent)
            parent = child
        yield parent
    finally:
        os.close(parent)


def _link(source, target, parent, *, source_parent=None):
    if parent is None:
        os.link(source, target)
    else:
        os.link(source, target, src_dir_fd=source_parent, dst_dir_fd=parent, follow_symlinks=False)


def _compare_destination(target, parent, relative, expected):
    digest, _, _ = _measure(target, expected, dir_fd=parent)
    if digest != expected:
        raise _conflict(relative, expected, digest) from None


def _publish_across_filesystems(archive, target, parent, relative, expected):
    """Verify a private copy on the destination filesystem before linking it."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    while True:
        basename = ".mona-stage-" + secrets.token_hex(16)
        temporary = target.with_name(basename) if parent is None else basename
        try:
            fd = os.open(temporary, flags, 0o600, dir_fd=parent)
            break
        except FileExistsError:
            continue
    try:
        with os.fdopen(fd, "wb") as destination, _open_regular(archive) as source:
            shutil.copyfileobj(source, destination, _CHUNK)
        digest, _, _ = _measure(temporary, expected, dir_fd=parent)
        if digest != expected:
            raise _Mismatch(f"Checksum mismatch after staging {relative}: expected {expected}, actual {digest}")
        _link(temporary, target, parent, source_parent=parent)
    finally:
        os.unlink(temporary, dir_fd=parent)


def _publish(archive, project, relative, final, expected):
    if models.project_path(project, relative) != final:
        raise DataError(f"Destination path changed during installation: {relative}")
    with _publication_parent(project, final) as parent:
        target = final if parent is None else final.name
        try:
            try:
                _link(archive, target, parent)
            except OSError as exc:
                if exc.errno != errno.EXDEV:
                    raise
                # A link across devices can fail before checking the target.
                # Avoid copying a large file if an existing target settles it.
                try:
                    _compare_destination(target, parent, relative, expected)
                except FileNotFoundError:
                    _publish_across_filesystems(archive, target, parent, relative, expected)
        except FileExistsError:
            _compare_destination(target, parent, relative, expected)
    archive.unlink()


@contextmanager
def project_lock(project, *, write=True):
    """Serialize project mutations using a guard never atomically replaced."""
    if os.name != "nt":
        import fcntl

        fd = os.open(project, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
            yield
        finally:
            os.close(fd)
        return
    if not write:
        # Offline inspection must not create a guard file on Windows.
        yield
        return
    import msvcrt

    guard_path = Path(project) / ".mona-project.lock"
    if guard_path.is_symlink():
        raise DataError(f"Unsafe project lock path: {guard_path}")
    with guard_path.open("a+b") as guard:
        guard.seek(0)
        while True:
            try:
                msvcrt.locking(guard.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError as exc:
                if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                    raise
                time.sleep(0.1)
        yield


def select_files(lock, only=None):
    datasets = lock["datasets"]
    selected = set(datasets) if only is None else set(only)
    unknown = selected - datasets.keys()
    if unknown:
        raise SpecError("unknown dataset: " + ", ".join(sorted(unknown)))
    return [
        (name, datasets[name], file)
        for name in sorted(selected)
        for file in sorted(datasets[name]["files"], key=lambda item: item["path"])
    ]


def check(selected, project):
    """Inspect the selected paths and return offline status rows without writes."""
    rows = []
    for name, _, file in selected:
        relative = file["path"]
        expected = file.get("checksum", "")
        try:
            digest, _, _ = _measure(models.project_path(project, relative), expected)
        except (FileNotFoundError, NotADirectoryError):
            status = "missing"
        except OSError:
            status = "unreadable"
        else:
            status = ("ok" if digest == expected else "mismatch") if expected else "unpinned"
        rows.append({"name": name, "path": relative, "status": status, "checksum": expected})
    return rows


@dataclass(frozen=True)
class _VerifiedDownload:
    name: str
    path: str
    archive: Path
    final: Path
    digest: str
    needs_pin: bool


@dataclass
class Acquisition:
    verified: list[_VerifiedDownload]
    failures: list[str]
    interrupted: bool

    def pinned_lock(self, lock):
        """Return the original lock if there are no new pins, or a lock ready to save."""
        pins = defaultdict(dict)
        for download in self.verified:
            if download.needs_pin:
                pins[download.name][download.path] = download.digest
        if not pins:
            return lock

        datasets = dict(lock["datasets"])
        for name, digests in pins.items():
            dataset = datasets[name]
            files = [
                models.with_checksum(file, digests[file["path"]], models.FIRST_ACQUISITION)
                if file["path"] in digests else file
                for file in dataset["files"]
            ]
            datasets[name] = {**dataset, "files": files}
        return {**lock, "datasets": datasets}

    def publish(self, project, *, pin_error):
        """Publish verified downloads whose pins are on disk, then report failures."""
        failures = self.failures.copy()
        if pin_error is not None:
            failures.append(f"Cannot save verified digests in mona.lock: {pin_error}")
        for download in self.verified:
            if download.needs_pin and pin_error is not None:
                continue
            try:
                _publish(download.archive, project, download.path, download.final, download.digest)
            except (DataError, OSError, SpecError) as exc:
                failures.append(f"{download.path}: {exc}")
        if self.interrupted:
            if failures:
                raise KeyboardInterrupt("\n".join(failures))
            raise KeyboardInterrupt
        if failures:
            raise DataError("\n".join(failures))


def acquire(selected, project, *, jobs=4, pin=False, locate=None):
    """Preflight the selection and collect its verified downloads under the project guard."""
    project = Path(project).resolve()
    if jobs < 1:
        raise SpecError("jobs must be positive")
    if not pin:
        pending = [f"{name}: {file['path']}" for name, _, file in selected if "checksum" not in file]
        if pending:
            raise SpecError("unpinned files:\n  " + "\n  ".join(pending) + "\nRun mona install --pin.")

    stop = Event()
    pool = ThreadPoolExecutor(max_workers=jobs)
    futures = {}
    interrupted = False
    try:
        for name, dataset, file in selected:
            future = pool.submit(_acquire, name, dataset, file, project, locate, stop)
            futures[future] = name, file
        for future in as_completed(futures):
            if isinstance(future.exception(), KeyboardInterrupt):
                raise KeyboardInterrupt
    except KeyboardInterrupt:
        interrupted = True
        stop.set()
    finally:
        pool.shutdown(wait=True, cancel_futures=interrupted)

    verified, failures = [], []
    for future, (name, file) in futures.items():
        if future.cancelled():
            continue
        try:
            result = future.result()
        except (_Cancelled, KeyboardInterrupt):
            continue
        except (DataError, OSError, SpecError) as exc:
            failures.append(f"{file['path']}: {exc}")
            continue
        if result is not None:
            archive, final, digest = result
            verified.append(_VerifiedDownload(name, file["path"], archive, final, digest, "checksum" not in file))
    return Acquisition(verified, failures, interrupted)
