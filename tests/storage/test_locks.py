"""Shared lock guards and atomic writes."""

import os
import stat

import pytest

from mona.core.file_lock import project_lock as pending_project_lock
from mona.storage.locks import atomic_write, process_lock, project_lock

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX descriptor-relative storage")


def test_project_lock_uses_the_pending_project_primitive():
    assert project_lock is pending_project_lock


def test_process_guard_is_persistent_and_refuses_links(tmp_path):
    guard = tmp_path / "cache.lock"
    with process_lock(guard):
        assert stat.S_IMODE(guard.stat().st_mode) == 0o600
    identity = guard.stat().st_ino
    with process_lock(guard, shared=True):
        assert guard.stat().st_ino == identity

    alias = tmp_path / "guard-symlink"
    alias.symlink_to(guard)
    with pytest.raises(OSError), process_lock(alias):
        pytest.fail("Lock followed a symlink")
    alias.unlink()
    os.link(guard, alias)
    with pytest.raises(OSError), process_lock(alias):
        pytest.fail("Lock accepted an externally linked guard")


def test_atomic_write_preserves_existing_bytes_and_refuses_linked_parent(tmp_path):
    parent = tmp_path / "metadata"
    parent.mkdir()
    path = parent / "record"
    atomic_write(path, b"initial")
    with pytest.raises(FileExistsError):
        atomic_write(path, b"rejected")
    assert path.read_bytes() == b"initial"
    atomic_write(path, b"final", overwrite=True)
    assert path.read_bytes() == b"final"
    assert list(parent.iterdir()) == [path]

    shortcut = tmp_path / "shortcut"
    shortcut.symlink_to(parent, target_is_directory=True)
    with pytest.raises(OSError):
        atomic_write(shortcut / "record", b"escaped", overwrite=True)
    assert path.read_bytes() == b"final"
