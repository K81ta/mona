import hashlib
import os
from threading import Barrier

import pytest
import tomlkit

from mona import cli, fetcher, models, operations

LOCAL = {"kind": "local"}
REMOTE = {"kind": "url", "url": "https://example.org/input"}


def _forbidden(*args, **kwargs):
    pytest.fail("unexpected retrieval or project write")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(operations, "_locator", _forbidden)
    monkeypatch.setattr(operations, "commit", _forbidden)
    monkeypatch.setattr(fetcher, "_retrieve", _forbidden)


def _project(path, entries, **carried):
    path.mkdir()
    inputs = [{"out": out, "source": source} for out, (source, _) in entries.items()]
    (path / "mona.toml").write_text(tomlkit.dumps({"version": 6, "input": inputs}), encoding="utf-8")
    contents = {out: content for out, (_, content) in entries.items()} | carried
    records = {out: {"size_bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
               for out, data in contents.items()}
    (path / "mona.lock").write_text(models.serialize_lock(records), encoding="utf-8")
    return path


def _put(root, out, data):
    path = root / out
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _restore(project, source, *args):
    return cli.main(["--project", str(project), "sync", "--locked", "--from", str(source), *args])


@pytest.mark.parametrize("args", [[], ["--update"], ["--prune", "out"]])
def test_from_requires_locked(tmp_path, args, capsys):
    assert cli.main(["--project", str(tmp_path), "sync", "--from", "mirror", *args]) == 2
    assert "--from requires --locked" in capsys.readouterr().err


def test_from_restores_remote_and_local_in_parallel_from_invocation_cwd(tmp_path, monkeypatch, capsys):
    archive = {"kind": "zenodo", "record": "1256592", "member": "other-name.txt"}
    project = _project(tmp_path / "project", {
        "data/archive.txt": (archive, b"published"),
        "data/local.txt": (LOCAL, b"local"),
        "present": (REMOTE, b"already here"),
    })
    invocation = tmp_path / "invocation"
    mirror = invocation / "mirror"
    _put(mirror, "data/archive.txt", b"published")
    _put(mirror, "data/local.txt", b"local")
    _put(project, "present", b"already here")
    monkeypatch.chdir(invocation)

    barrier = Barrier(2)
    original = fetcher._restore

    def concurrent(*args):
        barrier.wait(timeout=5)
        return original(*args)

    monkeypatch.setattr(fetcher, "_restore", concurrent)
    assert _restore(project, "mirror", "--jobs", "2") == 0
    assert capsys.readouterr().out == (
        "out\tstatus\ndata/archive.txt\trestored\ndata/local.txt\trestored\npresent\tpresent\n"
    )
    assert (project / "data/archive.txt").read_bytes() == b"published"
    assert (project / "data/local.txt").read_bytes() == b"local"


def test_from_keeps_invocation_cwd_during_destination_inspection(tmp_path, monkeypatch, capsys):
    project = _project(tmp_path / "project", {"a": (REMOTE, b"present"), "b": (LOCAL, b"restore")})
    invocation = tmp_path / "invocation"
    _put(project, "a", b"present")
    invocation.mkdir()
    monkeypatch.chdir(invocation)
    original = fetcher._inspect

    def inspect(project, final, *args, **kwargs):
        result = original(project, final, *args, **kwargs)
        if final.name == "a":
            monkeypatch.chdir(tmp_path)
            _put(invocation / "mirror", "b", b"restore")
        return result

    monkeypatch.setattr(fetcher, "_inspect", inspect)
    assert _restore(project, "mirror", "--jobs", "1") == 0
    assert capsys.readouterr().out == "out\tstatus\na\tpresent\nb\trestored\n"
    assert (project / "b").read_bytes() == b"restore"


def test_from_checks_existing_destinations_before_source_preflight(tmp_path, monkeypatch, capsys):
    project = _project(tmp_path / "project", {"a": (REMOTE, b"right"), "b": (LOCAL, b"other")})
    mirror = tmp_path / "mirror"
    _put(mirror, "a", b"right")
    conflicting = _put(project, "a", b"wrong")
    monkeypatch.setattr(fetcher, "_restore_source", _forbidden)

    assert _restore(project, mirror) == 1
    assert "a: Existing destination conflicts" in capsys.readouterr().err
    assert conflicting.read_bytes() == b"wrong"
    assert not (project / "b").exists()

    _put(project, "a", b"right")
    assert _restore(project, tmp_path / "missing-directory", "a") == 0
    assert capsys.readouterr().out == "out\tstatus\na\tpresent\n"


@pytest.mark.parametrize("invalid", ["missing", "overlap", "directory", "escape", "loop"])
def test_from_preflights_all_missing_sources_before_copying(tmp_path, monkeypatch, capsys, invalid):
    project = _project(tmp_path / "project", {"mirror/x": (REMOTE, b"ok"), "x": (LOCAL, b"ok")})
    mirror = (project if invalid == "overlap" else tmp_path) / "mirror"
    _put(mirror, "mirror/x", b"ok")
    source = mirror / "x"
    if invalid == "directory":
        source.mkdir()
    if invalid in {"escape", "loop"}:
        if os.name == "nt":
            pytest.skip("creating symlinks on Windows may require elevated privileges")
        source.symlink_to(_put(tmp_path, "outside", b"ok") if invalid == "escape" else source.name)
    monkeypatch.setattr(fetcher, "_restore", _forbidden)

    assert _restore(project, mirror, "--jobs", "2") == 1
    assert "x: Cannot use restore source" in capsys.readouterr().err
    assert not (project / "x").exists()


@pytest.mark.skipif(os.name == "nt", reason="creating symlinks on Windows may require elevated privileges")
def test_from_resolves_internal_symlinks(tmp_path, capsys):
    project = _project(tmp_path / "project", {"input/alias": (LOCAL, b"data")})
    mirror = tmp_path / "mirror"
    _put(mirror, "storage/file", b"data")
    (mirror / "storage/alias").symlink_to("file")
    (mirror / "input").symlink_to("storage", target_is_directory=True)
    mirror_alias = tmp_path / "mirror-alias"
    mirror_alias.symlink_to(mirror, target_is_directory=True)

    assert _restore(project, mirror_alias) == 0
    assert capsys.readouterr().out == "out\tstatus\ninput/alias\trestored\n"
    assert (project / "input/alias").read_bytes() == b"data"


def test_from_rejects_wrong_sha256_and_keeps_other_verified_copies(tmp_path, capsys):
    project = _project(tmp_path / "project", {"good": (LOCAL, b"ok"), "nested/bad": (REMOTE, b"no")})
    mirror = tmp_path / "mirror"
    _put(mirror, "good", b"ok")
    _put(mirror, "nested/bad", b"xx")

    assert _restore(project, mirror, "--jobs", "2") == 1
    assert "nested/bad: Source mismatch" in capsys.readouterr().err
    assert (project / "good").read_bytes() == b"ok"
    assert not (project / "nested").exists()
    assert not list(project.glob(f"{models.DATA_STAGE_PREFIX}*"))


@pytest.mark.skipif(os.name == "nt", reason="creating symlinks on Windows may require elevated privileges")
def test_from_checks_collisions_with_carried_records(tmp_path, monkeypatch, capsys):
    project = _project(tmp_path / "project", {"alias": (REMOTE, b"data")}, original=b"data")
    (project / "alias").symlink_to("original")
    monkeypatch.setattr(fetcher, "_open_regular", _forbidden)

    assert _restore(project, tmp_path / "mirror", "alias") == 2
    assert "duplicate destination path" in capsys.readouterr().err
