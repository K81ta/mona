import hashlib
from pathlib import Path

import pytest

from mona import cli, fetcher, models, operations


def _record(data):
    return {"size_bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def _forbidden(*args, **kwargs):
    pytest.fail("the command attempted an operation outside its scope")


@pytest.fixture
def scoped_project(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    declared = {"dir/z", "dir/nested/a", "dir/unlocked", "dir-other/file", "outside"}
    locked = {"dir/z", "dir/nested/a", "dir/old", "old-only/file", "dir-other/file", "outside"}
    assert cli.main(["add", *sorted(declared)]) == 0
    capsys.readouterr()
    for out in declared | locked | {"dir/unlisted/file"}:
        path = Path(out)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(out.encode())
    records = {out: _record(out.encode()) for out in locked}
    Path("mona.lock").write_text(models.serialize_lock(records))
    return records


def test_offline_check_expands_lock_paths_only(scoped_project, monkeypatch, capsys):
    Path("dir/old").unlink()
    snapshot = operations.snapshot

    def lock_snapshot(path):
        assert path.name == "mona.lock"
        return snapshot(path)

    monkeypatch.setattr(operations, "snapshot", lock_snapshot)
    monkeypatch.setattr(operations, "MetadataClient", _forbidden)
    assert cli.main(["check", "dir/z", "dir/nested/", "dir/", "dir/"]) == 1
    assert capsys.readouterr().out == "out\tstatus\tsha256\n" + "".join(
        f"{out}\t{status}\t{scoped_project[out]['sha256']}\n"
        for out, status in (("dir/nested/a", "ok"), ("dir/old", "missing"), ("dir/z", "ok"))
    )

    monkeypatch.setattr(fetcher, "check", _forbidden)
    assert cli.main(["check", "dir/", "dir/unlisted/", "unused/"]) == 2
    result = capsys.readouterr()
    assert result.out == ""
    assert "unknown output path: 'dir/unlisted/', 'unused/'" in result.err


def test_manifest_check_expands_declared_and_locked_paths(scoped_project, monkeypatch, capsys):
    monkeypatch.setattr(fetcher, "check", _forbidden)
    monkeypatch.setattr(operations, "MetadataClient", _forbidden)
    assert cli.main(["check", "--manifest", "dir/"]) == 1
    assert capsys.readouterr().out == (
        "out\tstatus\ndir/nested/a\tlocked\ndir/old\tremoved\ndir/unlocked\tunlocked\ndir/z\tlocked\n"
    )


def test_locked_sync_expands_declared_paths_only(scoped_project, monkeypatch, capsys):
    monkeypatch.setattr(operations, "MetadataClient", _forbidden)
    assert cli.main(["sync", "--locked", "dir/nested/a", "dir/nested/"]) == 0
    assert capsys.readouterr().out == "out\tstatus\ndir/nested/a\tpresent\n"

    monkeypatch.setattr(fetcher, "sync", _forbidden)
    assert cli.main(["sync", "--locked", "old-only/"]) == 2
    assert "unknown output path: 'old-only/'" in capsys.readouterr().err
    assert cli.main(["sync", "--locked", "dir/"]) == 1
    result = capsys.readouterr()
    assert result.out == ""
    assert "dir/unlocked: no locked digest" in result.err
    assert "dir/old" not in result.err


@pytest.mark.parametrize("mode", [[], ["--update"]])
def test_directory_sync_keeps_unselected_lock_records(scoped_project, mode, monkeypatch, capsys):
    monkeypatch.setattr(operations, "MetadataClient", _forbidden)
    Path("outside").unlink()
    selected = Path("dir/nested/a")
    if mode:
        selected.write_bytes(b"updated")
    assert cli.main(["sync", *mode, "dir/unlocked", "dir/nested/"]) == 0
    rows = capsys.readouterr().out.splitlines()
    assert [row.split("\t")[0] for row in rows] == ["out", "dir/nested/a", "dir/unlocked"]
    assert models.loads_lock(Path("mona.lock").read_bytes()) == scoped_project | {
        "dir/nested/a": _record(selected.read_bytes()),
        "dir/unlocked": _record(b"dir/unlocked"),
    }
