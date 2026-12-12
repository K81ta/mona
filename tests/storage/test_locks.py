"""Shared lock guards and atomic writes."""

import errno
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
    with pytest.raises(FileNotFoundError), process_lock(guard, shared=True, create=False):
        pytest.fail("A read-only lock created its missing guard")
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


@pytest.mark.parametrize("redirect", [False, True], ids=["regular-winner", "symlink-winner"])
def test_process_guard_handles_a_concurrently_created_file(tmp_path, monkeypatch, redirect):
    guard = tmp_path / "contended.lock"
    target = tmp_path / "unrelated"
    target.write_bytes(b"untouched")
    real_open = os.open
    winner = None

    def racing_open(name, flags, mode=0o777, *, dir_fd=None):
        nonlocal winner
        if name == guard.name and flags & os.O_CREAT and winner is None:
            if redirect:
                guard.symlink_to(target)
            else:
                fd = real_open(name, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=dir_fd)
                os.close(fd)
            winner = guard.lstat()
            # Darwin may return ENOENT after losing a concurrent openat(O_CREAT).
            if flags & os.O_EXCL:
                raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), name)
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), name)
        return real_open(name, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", racing_open)
    if redirect:
        with pytest.raises(OSError) as error, process_lock(guard):
            pytest.fail("Lock followed a concurrently installed symlink")
        assert error.value.errno == errno.ELOOP
        assert target.read_bytes() == b"untouched"
    else:
        with process_lock(guard):
            assert winner is not None and os.path.samestat(guard.stat(), winner)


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
