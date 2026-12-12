import ctypes
import hashlib
import os
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from mona.core import file_lock


def test_project_lock_blocks_an_independent_writer_without_creating_a_guard(tmp_path):
    import fcntl

    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with file_lock.project_lock(tmp_path, write=False):
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
        with file_lock.project_lock(tmp_path), pytest.raises(BlockingIOError):
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(fd)
    assert list(tmp_path.iterdir()) == []


def test_windows_mutex_uses_a_named_handle_and_releases_it_on_error(tmp_path, monkeypatch):
    handle = 87
    kernel = SimpleNamespace(
        CreateMutexW=Mock(return_value=handle),
        WaitForSingleObject=Mock(side_effect=[0x102, 0x80]),
        ReleaseMutex=Mock(return_value=True),
        CloseHandle=Mock(return_value=True),
    )
    load = Mock(return_value=kernel)
    monkeypatch.setattr(ctypes, "WinDLL", load, raising=False)
    with pytest.raises(RuntimeError, match="during project operation"), file_lock._windows_lock(tmp_path):
        raise RuntimeError("during project operation")
    load.assert_called_once_with("kernel32", use_last_error=True)
    identity = hashlib.sha256(os.fsencode(os.path.normcase(tmp_path.resolve()))).hexdigest()
    kernel.CreateMutexW.assert_called_once_with(None, False, f"Global\\mona-project-{identity}")
    assert kernel.WaitForSingleObject.call_args_list == [call(handle, 100)] * 2
    kernel.ReleaseMutex.assert_called_once_with(handle)
    kernel.CloseHandle.assert_called_once_with(handle)
    assert list(tmp_path.iterdir()) == []



def test_nested_project_lock_keeps_outer_writer_exclusive(tmp_path):
    import fcntl

    with file_lock.project_lock(tmp_path):
        with file_lock.project_lock(tmp_path), file_lock.project_lock(tmp_path, write=False):
            assert tmp_path.is_dir()
        fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)
    with (
        file_lock.project_lock(tmp_path, write=False),
        pytest.raises(RuntimeError, match="Cannot upgrade"),
        file_lock.project_lock(tmp_path),
    ):
        raise AssertionError("A reader cannot take a nested writer lock")
