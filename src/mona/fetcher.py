"""Download into resumable staging files and install verified distribution files."""

import errno
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from .models import DataError, SpecError

_CHUNK = 1024 * 1024


def _key(value):
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _child(root, relative):
    parts = Path(relative).parts
    if not parts or Path(relative).is_absolute() or ".." in parts:
        raise DataError(f"Unsafe installation path: {relative}")
    path = root
    for part in parts:
        path = path / part
        if path.is_symlink():
            raise DataError(f"Unexpected symbolic link: {path}")
    return path


def _measure(path, file):
    """Read once, checking any upstream evidence while computing the digest."""
    if not path.is_file():
        raise DataError(f"Missing or non-regular file: {path}")
    expected = file.get("checksum", "")
    algorithm = expected.partition(":")[0]
    digest = hashlib.md5() if algorithm == "md5" else hashlib.sha256()
    bsd = 0
    size = 0
    with path.open("rb") as stream:
        while chunk := stream.read(_CHUNK):
            size += len(chunk)
            digest.update(chunk)
            if algorithm == "bsd":
                for byte in chunk:
                    bsd = (((bsd >> 1) | ((bsd & 1) << 15)) + byte) & 0xffff
    if "size_bytes" in file and size != file["size_bytes"]:
        raise DataError(f"Size mismatch for {file['path']} ({path}): expected {file['size_bytes']}, got {size}")
    checksum = f"{digest.name}:{digest.hexdigest()}"
    if algorithm == "bsd":
        matches = (bsd, (size + 1023) // 1024) == tuple(map(int, expected.split(":")[1:]))
    else:
        matches = not expected or checksum == expected.lower()
    if not matches:
        raise DataError(f"Checksum mismatch for {file['path']} ({path}): expected {expected}")
    return {"checksum": checksum, "size_bytes": size}


def local_identity(project, path):
    return {"path": path, **_measure(_child(project, path), {"path": path})}


def _transfer(targets, work, jobs):
    with tempfile.TemporaryDirectory(prefix="aria-", dir=work) as batch:
        listing = Path(batch) / "inputs"
        with listing.open("w", encoding="utf-8") as stream:
            for file, archive in targets:
                url = file["url"]
                if url.startswith("sdl://"):
                    from .providers.reads import fresh_sdl_url

                    url = fresh_sdl_url(file["run"], file)
                if urlsplit(url).scheme not in {"https", "http", "ftp"} or any(
                    c.isspace() for c in url
                ):
                    raise DataError(f"Invalid download URL for {file['path']}")
                stream.write(f"{url}\n  out={archive.name}\n")
        args = [
            "aria2c",
            "--no-conf=true",
            f"--input-file={listing}",
            f"--dir={work}",
            f"--max-concurrent-downloads={jobs}",
            "--max-connection-per-server=2",
            "--split=2",
            "--continue=true",
            "--follow-torrent=false",
            "--follow-metalink=false",
            "--max-tries=5",
            "--retry-wait=3",
            "--auto-file-renaming=false",
            "--file-allocation=none",
            "--save-session-interval=0",
            "--download-result=hide",
        ]
        try:
            subprocess.run(args, check=True, stdout=sys.stderr)
        except FileNotFoundError as exc:
            raise DataError("aria2c executable was not found") from exc
        except subprocess.CalledProcessError as exc:
            if exc.returncode in {-2, 130}:
                raise KeyboardInterrupt from exc
            raise DataError(f"aria2c exited with status {exc.returncode}") from exc


def _publish(archive, final):
    final.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(archive, final)
    except FileExistsError as exc:
        raise DataError(f"Existing path blocks installation: {final}") from exc
    archive.unlink()


def _check_existing(path, file):
    if not path.is_file():
        raise DataError(f"Existing path blocks installation: {path}")
    try:
        _measure(path, file)
    except DataError as exc:
        raise DataError(f"Existing file blocks installation: {path}. {exc}") from exc


def _materialize(files, root, work, jobs, *, pin):
    staged = []
    transfers = []
    identities = {}
    recovered = {}
    for file in files:
        final = _child(root, file["path"])
        for parent in final.parents:
            if parent == root:
                break
            if parent.exists() and not parent.is_dir():
                raise DataError(f"Existing path blocks installation: {parent}")
        archive = _child(work, _key(file) + ".download")
        control = _child(work, archive.name + ".aria2")
        if final.exists():
            info = final.stat()
            identity = (info.st_dev, info.st_ino)
            if identity in identities:
                raise DataError(f"Installation paths share a file: {identities[identity]} and {final}")
            identities[identity] = final
            if not pin:
                _check_existing(final, file)
                archive.unlink(missing_ok=True)
                continue
        staged.append((file, archive, final))
        # An unpinned transfer has no expected digest to authenticate stale
        # staging bytes, including a partial from an earlier source revision.
        if pin:
            archive.unlink(missing_ok=True)
            control.unlink(missing_ok=True)
        elif archive.is_file() and not control.exists():
            try:
                recovered[archive] = _measure(archive, file)
                continue
            except DataError:
                archive.unlink()
        transfers.append((file, archive))
    if transfers:
        _transfer(transfers, work, jobs)
    verified = []
    for file, archive, final in staged:
        if not archive.is_file() or archive.with_suffix(".download.aria2").exists():
            raise DataError(f"Incomplete transfer for {file['path']}")
        try:
            identity = recovered.get(archive) or _measure(archive, file)
        except DataError:
            archive.unlink(missing_ok=True)
            raise
        if pin:
            file.update(identity)
            if final.exists():
                try:
                    _check_existing(final, file)
                finally:
                    archive.unlink()
                continue
        verified.append((archive, file["path"]))
    for archive, relative in verified:
        _publish(archive, _child(root, relative))


def _with_staging(files, root, jobs, *, pin=False):
    if not files:
        return
    root = Path(root).resolve()
    work = _child(root, ".tmp")
    work.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with exclusive_lock(_child(work, "install.lock")):
            _materialize(files, root, work, jobs, pin=pin)
    except OSError as exc:
        raise DataError(str(exc)) from exc


def pin_missing(lock, root, offline):
    files = [f for p in lock["packages"] for f in p["files"]
             if not f.get("checksum", "").startswith(("md5:", "sha256:"))]
    if files and offline:
        raise DataError(f"offline: locking {files[0]['path']} requires a source download")
    _with_staging(files, root, 4, pin=True)


@contextmanager
def exclusive_lock(path: Path):
    """Serialize cooperating processes using an OS lock released on process exit."""
    with path.open("a+b") as guard:
        if os.name == "nt":
            import msvcrt

            guard.seek(0)
            while True:
                try:
                    msvcrt.locking(guard.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                        raise
                    time.sleep(0.1)
        else:
            import fcntl

            fcntl.flock(guard, fcntl.LOCK_EX)
        yield


def install(lock, root: Path, only=None, jobs=4):
    """Install selected packages into the destination root from a validated lock."""
    if jobs < 1:
        raise SpecError("jobs must be positive")
    names = {p["name"] for p in lock["packages"]}
    selected = names if only is None else set(only)
    unknown = selected - names
    if unknown:
        raise SpecError("Unknown package(s): " + ", ".join(sorted(unknown)))
    files = []
    for package in lock["packages"]:
        if package["name"] not in selected:
            continue
        if package["category"] == "local":
            for file in package["files"]:
                _measure(_child(Path.cwd(), file["path"]), file)
        else:
            files.extend(package["files"])
    _with_staging(files, root, jobs)
