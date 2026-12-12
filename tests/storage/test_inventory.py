import os
from pathlib import Path

import pytest

from mona.contracts.storage import InventoryEntry, InventoryRequest
from mona.core.canonical import ValidationError
from mona.core.models import Content
from mona.storage.inventory import (
    generate_inventory,
    inventory_from_entries,
    measure_scoped_file,
)


def _files(root: Path, reversed_order: bool = False) -> None:
    (root / "nested").mkdir(parents=True)
    files = [("nested/β.txt", b"second"), ("a.txt", b"first"), ("empty.txt", b"")]
    for path, data in reversed(files) if reversed_order else files:
        (root / path).write_bytes(data)


def test_inventory_is_root_independent_and_has_only_objective_fields(tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    _files(first)
    _files(second, reversed_order=True)
    expected = (
        InventoryEntry("a.txt", Content.from_bytes(b"first")),
        InventoryEntry("empty.txt", Content.from_bytes(b"")),
        InventoryEntry("nested/β.txt", Content.from_bytes(b"second")),
    )
    all_files = generate_inventory(InventoryRequest(first))
    assert all_files.entries == expected
    assert all_files.inventory_id.startswith("inventory:sha256:")
    assert all_files == generate_inventory(InventoryRequest(second))
    assert all_files == generate_inventory(
        InventoryRequest(first, ("nested", "a.txt", "nested/β.txt", "empty.txt"))
    )
    assert all_files == inventory_from_entries(reversed(expected))
    os.utime(first / "a.txt", (0, 0))
    assert all_files == generate_inventory(InventoryRequest(first))
    (first / "a.txt").rename(first / "b.txt")
    assert (
        all_files.inventory_id
        != generate_inventory(InventoryRequest(first)).inventory_id
    )


def test_inventory_rejects_explicit_unsafe_paths_and_skips_unscoped_links(tmp_path):
    data = tmp_path / "data"
    _files(data)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").write_bytes(b"secret")
    (data / "directory-link").symlink_to(outside, target_is_directory=True)
    (data / "file-link").symlink_to(outside / "secret")
    os.mkfifo(data / "pipe")
    assert len(generate_inventory(InventoryRequest(data)).entries) == 3
    for path in ("../outside/secret", "directory-link", "file-link", "pipe"):
        with pytest.raises(ValidationError):
            generate_inventory(InventoryRequest(data, (path,)))
    with pytest.raises(OSError):
        measure_scoped_file(data, "directory-link/secret")
    (outside / "nested").mkdir()
    (outside / "nested" / "secret").write_bytes(b"secret")
    disguised_root = data / "directory-link" / "nested"
    with pytest.raises(OSError):
        generate_inventory(InventoryRequest(disguised_root))
    with pytest.raises(OSError):
        measure_scoped_file(disguised_root, "secret")


def test_inventory_rejects_conflicting_observations_of_one_path():
    with pytest.raises(ValidationError, match="Conflicting measurements"):
        inventory_from_entries(
            (
                InventoryEntry("file", Content.from_bytes(b"first")),
                InventoryEntry("file", Content.from_bytes(b"second")),
            )
        )
