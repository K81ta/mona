import os
import shutil
import stat
import subprocess
from contextlib import contextmanager

import pytest

from mona import cli, fetcher, models, project
from mona.models import DataError

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX file permissions")


def _mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def _assert_private_stage(parent, prefix):
    stage, = parent.glob(prefix + "*")
    assert stage.is_dir() and _mode(stage) & 0o777 == 0o700
    staged_file, = stage.iterdir()
    assert _mode(staged_file) == 0o600


@pytest.mark.parametrize("mask, expected", [(0o077, 0o600), (0o027, 0o640)])
def test_sync_and_project_creation_use_umask(tmp_path, monkeypatch, mask, expected):
    project_args = ["--project", str(tmp_path)]
    final = tmp_path / "complete" / "file"
    final.parent.mkdir()

    def transfer(url, receive, reset, *, stop, retry):
        _assert_private_stage(final.parent, models.DATA_STAGE_PREFIX)
        receive(b"payload")
        _assert_private_stage(final.parent, models.DATA_STAGE_PREFIX)

    monkeypatch.setattr(fetcher, "_http", transfer)
    previous_mask = os.umask(mask)
    try:
        assert cli.main([*project_args, "init"]) == 0
        assert cli.main([*project_args, "add", "https://example.org/file", "--out", "complete/file"]) == 0
        assert cli.main([*project_args, "sync"]) == 0
        control = tmp_path / "control"
        control.touch(mode=0o666)
    finally:
        os.umask(previous_mask)

    assert final.read_bytes() == b"payload"
    assert {_mode(path) for path in (final, tmp_path / "mona.toml", tmp_path / "mona.lock", control)} == {expected}
    assert not list(tmp_path.rglob(".mona*"))


def test_metadata_replacement_retains_permissions_and_cleans_staging(tmp_path, monkeypatch):
    path = tmp_path / "mona.toml"
    path.write_text("before")
    path.chmod(0o664)
    fsync = os.fsync

    def private_fsync(fd):
        _assert_private_stage(tmp_path, ".mona.toml.")
        return fsync(fd)

    monkeypatch.setattr(project.os, "fsync", private_fsync)
    with pytest.raises(DataError, match="project files changed"):
        project.commit(path, "failed", unchanged=lambda: False)
    assert path.read_text() == "before" and _mode(path) == 0o664
    project.commit(path, "after", unchanged=lambda: True)
    assert path.read_text() == "after" and _mode(path) == 0o664
    assert list(tmp_path.iterdir()) == [path]


@pytest.fixture
def default_acl():
    if not (shutil.which("setfacl") and shutil.which("getfacl")):
        pytest.skip("setfacl and getfacl are required")

    def set_acl(path, *, user, group):
        for uid, gid in [(65534, 65534), (os.getuid(), os.getgid())]:
            rule = f"d:u::rwx,d:u:{uid}:{user},d:g::r-x,d:g:{gid}:{group},d:m::rwx,d:o::---"
            result = subprocess.run(["setfacl", "-m", rule, str(path)], check=False, capture_output=True, text=True,
                                    env={**os.environ, "LC_ALL": "C"})
            if result.returncode == 0:
                return uid, gid
            if "Operation not supported" in result.stderr:
                pytest.skip("filesystem does not support POSIX ACLs")
            # A user namespace may not map 65534. Use the mapped caller IDs then.
            if "Invalid argument" not in result.stderr:
                break
        pytest.fail(result.stderr)

    return set_acl


def _acl(path):
    return subprocess.check_output(["getfacl", "-cne", path.name], text=True, cwd=path.parent)


@pytest.mark.parametrize("parent_state", ["existing", "missing", "created_during_transfer"])
def test_sync_and_project_creation_inherit_default_acl(tmp_path, monkeypatch, default_acl, parent_state):
    parent = tmp_path / "nested" / "destination"
    if parent_state == "existing":
        parent.mkdir(parents=True)
        default_acl(parent, user="r--", group="rw-")
    uid, gid = default_acl(tmp_path, user="rw-", group="r--")
    stage = fetcher._stage
    stage_count = 0

    def count_stage(directory):
        nonlocal stage_count
        stage_count += 1
        return stage(directory)

    def transfer(url, receive, reset, *, stop, retry):
        nearest = parent if parent_state == "existing" else tmp_path
        _assert_private_stage(nearest, models.DATA_STAGE_PREFIX)
        receive(b"payload")
        if parent_state == "created_during_transfer":
            parent.mkdir(parents=True)
            default_acl(parent, user="r--", group="rw-")

    monkeypatch.setattr(fetcher, "_stage", count_stage)
    monkeypatch.setattr(fetcher, "_http", transfer)
    args = ["--project", str(tmp_path)]
    previous_mask = os.umask(0o077)
    try:
        assert cli.main([*args, "add", "https://example.org/file", "--out", "nested/destination/file"]) == 0
        assert cli.main([*args, "sync"]) == 0
        data_control, project_control = parent / "control", tmp_path / "control"
        data_control.touch(mode=0o666)
        project_control.touch(mode=0o666)
    finally:
        os.umask(previous_mask)

    final = parent / "file"
    assert final.read_bytes() == b"payload"
    assert stage_count == (2 if parent_state == "created_during_transfer" else 1)
    for actual, control in [(final, data_control), (tmp_path / "mona.toml", project_control),
                            (tmp_path / "mona.lock", project_control)]:
        assert _mode(actual) == _mode(control) == 0o660
        actual_acl = _acl(actual)
        assert f"user:{uid}:" in actual_acl and f"group:{gid}:" in actual_acl
        assert actual_acl == _acl(control)
    assert not list(tmp_path.rglob(".mona*"))


@pytest.mark.parametrize("failure, exit_code", [(OSError("restage failed"), 1), (KeyboardInterrupt(), 130)])
def test_failed_restage_removes_only_new_empty_parents(tmp_path, monkeypatch, failure, exit_code):
    existing = tmp_path / "existing"
    existing.mkdir()
    raced = existing / "raced"
    final = raced / "new" / "nested" / "file"

    def transfer(url, receive, reset, *, stop, retry):
        receive(b"payload")
        raced.mkdir()

    original_stage = fetcher._stage
    stage_count = 0

    @contextmanager
    def stage(directory):
        nonlocal stage_count
        stage_count += 1
        with original_stage(directory) as staged:
            if stage_count == 2:
                _assert_private_stage(final.parent, models.DATA_STAGE_PREFIX)
                raise failure
            yield staged

    monkeypatch.setattr(fetcher, "_http", transfer)
    monkeypatch.setattr(fetcher, "_stage", stage)
    args = ["--project", str(tmp_path)]
    assert cli.main([*args, "add", "https://example.org/file", "--out", final.relative_to(tmp_path).as_posix()]) == 0
    assert cli.main([*args, "sync"]) == exit_code
    assert stage_count == 2
    assert list(existing.iterdir()) == [raced]
    assert list(raced.iterdir()) == []
    assert not (tmp_path / "mona.lock").exists()
    assert not list(tmp_path.rglob(".mona*"))


@pytest.mark.parametrize("parent_state", ["nonempty", "replaced"])
def test_failed_publish_preserves_nonempty_or_replaced_parent(tmp_path, monkeypatch, parent_state):
    final = tmp_path / "new" / "nested" / "file"

    def transfer(url, receive, reset, *, stop, retry):
        receive(b"payload")

    other_file = final.parent / "other-file"
    moved_parent = tmp_path / "moved"

    def fail_link(source, source_parent, target, target_parent):
        if parent_state == "nonempty":
            other_file.write_bytes(b"another worker's file")
        else:
            final.parent.rename(moved_parent)
            final.parent.mkdir()
        raise OSError("publish failed")

    monkeypatch.setattr(fetcher, "_http", transfer)
    monkeypatch.setattr(fetcher, "_link", fail_link)
    args = ["--project", str(tmp_path)]
    assert cli.main([*args, "add", "https://example.org/file", "--out", "new/nested/file"]) == 0
    assert cli.main([*args, "sync"]) == 1
    assert not final.exists()
    if parent_state == "nonempty":
        assert other_file.read_bytes() == b"another worker's file"
    else:
        assert list(final.parent.iterdir()) == []
        assert moved_parent.is_dir()
    assert not (tmp_path / "mona.lock").exists()
    assert not list(tmp_path.rglob(".mona*"))
