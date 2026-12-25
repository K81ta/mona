"""Generate deterministic, incompressible local fixtures without external data."""

from __future__ import annotations

import argparse
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

SEED = "mona-bench-v1"


@dataclass(frozen=True)
class File:
    name: str
    size: int
    sha256: str

    @property
    def placement(self):
        return f"data/{self.name}"


def fixture_bytes(name: str, size: int) -> bytes:
    return hashlib.shake_256(f"{SEED}/{name}".encode()).digest(size)


def make_files(directory: Path, count: int, size: int, *, prefix="input"):
    directory.mkdir(parents=True, exist_ok=True)
    files = []
    for index in range(count):
        name = f"{prefix}-{index:05d}.bin"
        contents = fixture_bytes(name, size)
        (directory / name).write_bytes(contents)
        files.append(File(name, size, hashlib.sha256(contents).hexdigest()))
    return tuple(files)


def verify(directory, files):
    """Check both fixture completeness and exact bytes at declared paths."""
    expected = {item.placement for item in files}
    actual = {
        path.relative_to(directory).as_posix()
        for path in (directory / "data").rglob("*")
        if path.is_file()
    }
    if expected != actual:
        raise AssertionError(f"Unexpected paths: missing={expected - actual}, extra={actual - expected}")
    for item in files:
        path = directory / item.placement
        with path.open("rb") as stream:
            measured = hashlib.file_digest(stream, "sha256").hexdigest()
        if path.stat().st_size != item.size or measured != item.sha256:
            raise AssertionError(f"Unexpected content at {path}")


def portable_trace(value, substitutions):
    """Normalize fixture paths and URLs anywhere in a recorded CLI result."""
    if isinstance(value, dict):
        return {key: portable_trace(item, substitutions) for key, item in value.items()}
    if isinstance(value, list):
        return [portable_trace(item, substitutions) for item in value]
    if isinstance(value, str):
        for local, token in substitutions:
            value = value.replace(local, token)
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--files", type=int, default=24)
    parser.add_argument("--bytes", type=int, default=4 * 1024 * 1024)
    args = parser.parse_args()
    if min(args.files, args.bytes) < 1:
        parser.error("Fixture sizes must be positive")
    args.output.mkdir(parents=True, exist_ok=False)
    files = make_files(args.output / "data", args.files, args.bytes)
    (args.output / "files.json").write_text(
        json.dumps([vars(item) for item in files], indent=2) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
