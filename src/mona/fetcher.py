"""Download into resumable staging files and install verified distribution files."""

import errno
import gzip
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import zlib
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


class _ArchiveReader:
    """Update the archive checksums on the same reads used by gzip."""

    def __init__(self, stream, checksum, archive_digest):
        self.stream = stream
        self.count = 0
        self.checksum = checksum
        self.bsd = 0
        self.hashes = {}
        algorithm = checksum.partition(":")[0]
        if algorithm in {"sha256", "md5"}:
            self.hashes[algorithm] = hashlib.new(algorithm)
        if archive_digest and "sha256" not in self.hashes:
            self.hashes["sha256"] = hashlib.sha256()
        self.use_bsd = algorithm == "bsd"

    def read(self, size=-1):
        data = self.stream.read(size)
        self.count += len(data)
        for digest in self.hashes.values():
            digest.update(data)
        if self.use_bsd:
            total = self.bsd
            for byte in data:
                total = (((total >> 1) | ((total & 1) << 15)) + byte) & 0xFFFF
            self.bsd = total
        return data

    def verify(self, file):
        expected_size = file.get("size_bytes")
        if expected_size is not None and self.count != expected_size:
            raise DataError(
                f"Size mismatch for {file['path']}: expected {expected_size}, got {self.count}"
            )
        if self.checksum:
            fields = self.checksum.split(":")
            if self.use_bsd:
                matches = [self.bsd, (self.count + 1023) // 1024] == list(
                    map(int, fields[1:])
                )
            else:
                matches = self.hashes[fields[0]].hexdigest() == fields[1].lower()
            if not matches:
                raise DataError(
                    f"Checksum mismatch for {file['path']}: expected {self.checksum}"
                )


def _verify(archive, file, expanded):
    extract = file["extract"]
    digest = hashlib.sha256() if extract else None
    try:
        with archive.open("rb") as stream:
            reader = _ArchiveReader(stream, file.get("checksum", ""), not extract)
            if extract:
                if stream.peek(2)[:2] != b"\x1f\x8b":
                    raise DataError(f"Invalid gzip header for {file['path']}")
                with (
                    gzip.GzipFile(fileobj=reader, mode="rb") as payload,
                    expanded.open("wb") as output,
                ):
                    while chunk := payload.read(_CHUNK):
                        output.write(chunk)
                        digest.update(chunk)
            else:
                while reader.read(_CHUNK):
                    pass
            reader.verify(file)
            return (
                digest.hexdigest() if extract else reader.hashes["sha256"].hexdigest()
            )
    except (gzip.BadGzipFile, EOFError, zlib.error) as exc:
        raise DataError(f"Invalid gzip stream for {file['path']}: {exc}") from exc


def _transfer(targets, work, jobs):
    with tempfile.TemporaryDirectory(prefix="aria-", dir=work) as batch:
        listing = Path(batch) / "inputs"
        with listing.open("w", encoding="utf-8") as stream:
            for file, archive in targets:
                url = file["url"]
                if url.startswith("sdl://"):
                    from .providers.reads import fresh_sdl_url

                    url = fresh_sdl_url(file["run"], file)
                if urlsplit(url).scheme not in {"https", "http"} or any(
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


def _read_receipt(path, package):
    if not path.exists():
        return {}
    with path.open(encoding="utf-8") as stream:
        entries = json.load(stream)
    if not isinstance(entries, dict):
        raise DataError(f"Invalid installation receipt: {path}")
    for name, entry in entries.items():
        parts = Path(name).parts
        if (
            len(parts) < 2
            or parts[0] != package
            or ".." in parts
            or not isinstance(entry, dict)
        ):
            raise DataError(f"Invalid installation receipt: {path}")
    return entries


def _write_receipt(path, receipt):
    with tempfile.TemporaryDirectory(prefix="receipt-", dir=path.parent) as transaction:
        temporary = Path(transaction) / "receipt.json"
        with temporary.open("w", encoding="utf-8") as stream:
            json.dump(receipt, stream, sort_keys=True)
        os.replace(temporary, path)


def _matches(final, record, source):
    if (
        record.get("source") != source
        or not final.is_file()
        or final.stat().st_size != record.get("size")
    ):
        return False
    with final.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() == record.get("sha256")


def _layout_blockers(root, finals, stale):
    """Identify only managed paths that a file/directory layout change displaces."""
    files = set()
    directories = set()
    for final in finals:
        for parent in final.parents:
            if parent == root:
                break
            if parent.exists() and not parent.is_dir():
                if parent not in stale:
                    raise DataError(f"Unmanaged file blocks installation: {parent}")
                files.add(parent)
        if final.is_dir():
            managed_dirs = {
                p for old in stale if final in old.parents for p in old.parents
            }
            if final not in managed_dirs:
                raise DataError(f"Unmanaged directory blocks installation: {final}")
            # Even an empty local directory may contain user-managed state.
            for entry in final.rglob("*"):
                if entry.is_symlink():
                    raise DataError(f"Symbolic link blocks installation: {entry}")
                if entry.is_dir() and entry in managed_dirs:
                    directories.add(entry)
                elif entry.is_file() and entry in stale:
                    files.add(entry)
                else:
                    raise DataError(f"Unmanaged path blocks installation: {entry}")
            directories.add(final)
    return files, directories


def _publish(verified):
    # Keep the staging links until the entire group has been published. On a
    # late collision the next install can reuse them, even for extracted files.
    linked = []
    try:
        for content, final, archive, replace in verified:
            final.parent.mkdir(parents=True, exist_ok=True)
            if replace:
                os.replace(content, final)
            else:
                try:
                    os.link(content, final)
                except FileExistsError as exc:
                    raise DataError(f"Unmanaged path blocks installation: {final}") from exc
                linked.append((content, final))
    except (DataError, OSError, KeyboardInterrupt):
        for content, final in linked:
            if not final.is_symlink() and final.exists() and content.samefile(final):
                final.unlink()
        raise
    for content, final, archive, replace in verified:
        if not replace:
            content.unlink()
        archive.unlink(missing_ok=True)


def _install_locked(lock, root, work, selected, jobs):
    claimed = {f["path"] for p in lock["packages"] for f in p["files"]}
    packages = []
    transfers = []
    recovered = {}
    destinations = {}
    for package in lock["packages"]:
        name = package["name"]
        if name not in selected:
            continue
        receipt = _child(work, _key(name) + ".json")
        previous = _read_receipt(receipt, name)
        records = {}
        staged = []
        for file in package["files"]:
            relative = file["path"]
            if Path(relative).parts[:1] != (name,) or name == ".tmp":
                raise DataError(f"Invalid installation path: {relative}")
            final = _child(root, relative)
            regular = final.is_file()
            if regular:
                info = final.stat()
                identity = (info.st_dev, info.st_ino)
                if identity in destinations:
                    raise DataError(f"Installation paths share a file: {destinations[identity]} and {final}")
                destinations[identity] = final
            source = _key([package["provider"], file])
            if _matches(final, previous.get(relative, {}), source):
                records[relative] = previous[relative]
                continue
            if relative not in previous and final.exists() and not final.is_dir():
                if not regular or file["extract"] or not file.get("checksum"):
                    raise DataError(f"Unmanaged path blocks installation: {final}")
                try:
                    digest = _verify(final, file, None)
                except DataError as exc:
                    raise DataError(f"Unmanaged file blocks installation: {final}. {exc}") from exc
                records[relative] = {
                    "source": source,
                    "sha256": digest,
                    "size": final.stat().st_size,
                }
                continue
            archive = _child(work, source + ".download")
            control = _child(work, archive.name + ".aria2")
            expanded = _child(work, source + ".expanded")
            staged.append((file, source, final, archive, expanded, relative in previous and regular))
            if archive.is_file() and not control.exists():
                # A previous invocation may have stopped after its transfer.
                try:
                    recovered[source] = _verify(archive, file, expanded)
                    continue
                except DataError:
                    archive.unlink()
                    expanded.unlink(missing_ok=True)
            transfers.append((file, archive))
        stale = {_child(root, rel) for rel in previous.keys() - claimed}
        _layout_blockers(root, (item[2] for item in staged), stale)
        packages.append((receipt, previous, records, staged, stale))
    if transfers:
        _transfer(transfers, work, jobs)
    for receipt, previous, records, staged, stale in packages:
        verified = []
        for file, source, final, archive, expanded, replace in staged:
            if not archive.is_file() or archive.with_suffix(".download.aria2").exists():
                raise DataError(f"Incomplete transfer for {file['path']}")
            try:
                digest = recovered.get(source) or _verify(archive, file, expanded)
            except DataError:
                archive.unlink(missing_ok=True)
                expanded.unlink(missing_ok=True)
                raise
            content = expanded if file["extract"] else archive
            records[file["path"]] = {
                "source": source,
                "sha256": digest,
                "size": content.stat().st_size,
            }
            final = _child(root, file["path"])
            if not replace and final.exists() and not final.is_dir():
                raise DataError(f"Unmanaged path blocks installation: {final}")
            verified.append((content, final, archive, replace))
        files, directories = _layout_blockers(root, (item[1] for item in verified), stale)
        for path in files:
            path.unlink()
        for path in sorted(directories, key=lambda p: len(p.parts), reverse=True):
            path.rmdir()
        _publish(verified)
        for path in stale:
            if path.is_file():
                path.unlink()
        if previous != records:
            _write_receipt(receipt, records)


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
    if not selected:
        return
    try:
        root = Path(root).resolve()
        work = _child(root, ".tmp")
        work.mkdir(mode=0o700, parents=True, exist_ok=True)
        with exclusive_lock(_child(work, "install.lock")):
            _install_locked(lock, root, work, selected, jobs)
    except (OSError, json.JSONDecodeError) as exc:
        raise DataError(str(exc)) from exc
