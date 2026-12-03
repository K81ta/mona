import hashlib
from pathlib import Path

import pytest

from mona import cli
from mona.models import (
    SpecError,
    dump_lock,
    normalize_manifest,
    read_lock,
    read_manifest,
    validate_lock,
)

LEFT = "raw/sample_R1.dat"
RIGHT = "raw/sample_R2.dat"


def _digest(content):
    return "sha256:" + hashlib.sha256(content).hexdigest()


def _manifest(spec):
    return {"version": 3, "local": {"sample": spec}}


def _record(path, content=b"original"):
    return {"path": path, "size_bytes": len(content), "checksum": _digest(content)}


def _lock(*paths):
    return {"lock_version": 3, "directory": "data", "datasets": {"sample": {
        "category": "local", "spec": {"paths": [RIGHT, LEFT]}, "files": [_record(path) for path in paths],
    }}}


@pytest.mark.parametrize("spec", [
    {}, {"path": LEFT, "paths": [RIGHT]}, {"paths": []}, {"paths": LEFT}, {"paths": [LEFT, 0]},
    {"paths": [LEFT, LEFT]}, {"paths": [LEFT, "/outside"]}, {"paths": [LEFT, "../outside"]},
    {"paths": [LEFT, "raw/*.dat"]}, {"paths": [LEFT, "mona.lock"]},
    {"paths": [LEFT, RIGHT], "out": "other"}, {"paths": [LEFT, RIGHT], "out_dir": "other"},
])
def test_local_group_rejects_invalid_declarations(spec):
    with pytest.raises(SpecError):
        normalize_manifest(_manifest(spec))


@pytest.mark.parametrize("extra", [
    {"local": {"other": {"path": RIGHT}}},
    {"local": {"other": {"path": "raw"}}},
    {"url": {"other": {"url": "https://example.org/sample_R2.dat", "out_dir": "raw"}}},
    {"reference": {"other": {"out_dir": RIGHT}}},
])
def test_every_local_path_participates_in_manifest_collision_checks(extra):
    doc = _manifest({"paths": [LEFT, RIGHT]})
    for category, declarations in extra.items():
        doc.setdefault(category, {}).update(declarations)
    with pytest.raises(SpecError, match="duplicate destination path|collision"):
        normalize_manifest(doc)


def test_local_group_rejects_ancestor_and_symlink_collisions(tmp_path):
    with pytest.raises(SpecError, match="ancestor"):
        normalize_manifest(_manifest({"paths": ["raw", LEFT]}))

    project = tmp_path / "project"
    (project / "raw").mkdir(parents=True)
    (project / LEFT).write_bytes(b"data")
    (project / RIGHT).symlink_to(project / LEFT)
    with pytest.raises(SpecError, match="duplicate destination path"):
        normalize_manifest(_manifest({"paths": [LEFT, RIGHT]}), project=project)

    (project / RIGHT).unlink()
    outside = tmp_path / "external"
    outside.write_bytes(b"outside")
    (project / RIGHT).symlink_to(outside)
    with pytest.raises(SpecError, match="escapes the project"):
        normalize_manifest(_manifest({"paths": [LEFT, RIGHT]}), project=project)


def test_local_group_lock_is_sorted_and_accepts_one_element_array():
    lock = _lock(RIGHT, LEFT)
    dataset = validate_lock(lock)["datasets"]["sample"]
    assert dataset["spec"] == {"paths": [LEFT, RIGHT]}
    assert [file["path"] for file in dataset["files"]] == [LEFT, RIGHT]
    assert dump_lock(lock) == dump_lock(_lock(LEFT, RIGHT))

    lock = _lock(LEFT)
    lock["datasets"]["sample"]["spec"]["paths"] = [LEFT]
    single = dump_lock(lock)
    lock["datasets"]["sample"]["spec"] = {"path": LEFT}
    assert single == dump_lock(lock)


@pytest.mark.parametrize("paths", [
    (LEFT,), (LEFT, LEFT), (LEFT, "raw/undeclared.dat"), (LEFT, RIGHT, "raw/undeclared.dat"),
])
def test_local_group_lock_requires_exact_file_membership(paths):
    with pytest.raises(SpecError, match="locked local file paths do not match the declared paths"):
        validate_lock(_lock(*paths))


def test_local_group_collides_with_remote_file_found_during_resolution():
    lock = _lock(LEFT, RIGHT)
    lock["datasets"]["archive"] = {
        "category": "reference", "spec": {"out_dir": "raw"}, "resolved": {"provider": "gencode"},
        "files": [{"path": RIGHT, "member": Path(RIGHT).name}],
    }
    with pytest.raises(SpecError, match="duplicate destination path"):
        validate_lock(lock)


def test_local_group_cli_registers_and_verifies_in_place(monkeypatch, tmp_path, capsys):
    def no_network(*args, **kwargs):
        pytest.fail("local groups must not use the network")

    monkeypatch.setattr(cli, "MetadataClient", no_network)
    monkeypatch.setattr(cli.fetcher, "_download", no_network)
    producer = tmp_path / "producer"
    (producer / "raw").mkdir(parents=True)
    content = {LEFT: b"left", RIGHT: b"right"}
    for path, payload in content.items():
        (producer / path).write_bytes(payload)

    monkeypatch.chdir(producer)
    assert cli.main(["init"]) == 0
    capsys.readouterr()
    monkeypatch.chdir(producer / "raw")
    assert cli.main(["add", "local", RIGHT, LEFT, "--name", "sample"]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "sample\t\t2\t9\t0\t0\t"

    manifest, lock = producer / "mona.toml", producer / "mona.lock"
    dataset = read_lock(lock)["datasets"]["sample"]
    assert read_manifest(manifest)["local"]["sample"] == dataset["spec"] == {"paths": [LEFT, RIGHT]}
    assert [
        {key: file[key] for key in ("path", "size_bytes", "checksum")} for file in dataset["files"]
    ] == [_record(path, payload) for path, payload in content.items()]
    assert [file["checksum_source"] for file in dataset["files"]] == ["local-measurement"] * 2
    assert cli.main(["add", "local", LEFT, RIGHT, "--name", "sample"]) == 0
    capsys.readouterr()
    pinned = lock.read_bytes()

    recipient = tmp_path / "recipient"
    (recipient / "raw").mkdir(parents=True)
    (recipient / "mona.toml").write_bytes(manifest.read_bytes())
    copy = recipient / "mona.lock"
    copy.write_bytes(pinned)
    (recipient / LEFT).write_bytes(content[LEFT])
    monkeypatch.chdir(recipient)

    assert cli.main(["install", "--check", "--only", "sample"]) == 1
    assert [row.split("\t")[1:3] for row in capsys.readouterr().out.splitlines()[1:]] == [
        [LEFT, "ok"], [RIGHT, "missing"],
    ]
    assert cli.main(["install", "--only", "sample"]) == 1
    assert f"Missing local input: {RIGHT}" in capsys.readouterr().err
    (recipient / RIGHT).write_bytes(b"incorrect")
    assert cli.main(["install"]) == 1
    assert f"Checksum mismatch for {RIGHT}" in capsys.readouterr().err
    assert (recipient / RIGHT).read_bytes() == b"incorrect"
    (recipient / RIGHT).write_bytes(content[RIGHT])
    assert cli.main(["install"]) == 0
    assert cli.main(["install", "--check"]) == 0
    assert copy.read_bytes() == pinned
    assert {path: (recipient / path).read_bytes() for path in content} == content


def test_local_group_refresh_rehashes_but_lock_does_not(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("raw").mkdir()
    Path(LEFT).write_bytes(b"left")
    Path(RIGHT).write_bytes(b"right")
    assert cli.main(["init"]) == 0
    assert cli.main(["add", "local", RIGHT, LEFT, "--name", "sample"]) == 0
    lock = Path("mona.lock")
    before = lock.read_bytes()
    Path("mona.toml").write_text(f'version = 3\n\n[local.sample]\npaths = ["{LEFT}", "{RIGHT}"]\n')
    Path(RIGHT).unlink()
    assert cli.main(["lock"]) == 0
    assert cli.main(["lock", "--refresh", "sample"]) == 1
    assert lock.read_bytes() == before

    Path(RIGHT).write_bytes(b"changed")
    assert cli.main(["lock", "--refresh", "sample"]) == 0
    files = read_lock(lock)["datasets"]["sample"]["files"]
    assert [file["checksum"] for file in files] == [_digest(b"left"), _digest(b"changed")]
    assert [file["size_bytes"] for file in files] == [4, 7]


def test_local_group_rejects_directory_without_writing_project_files(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    Path("raw").mkdir()
    Path(LEFT).write_bytes(b"data")
    Path(RIGHT).mkdir()
    (Path(RIGHT) / "file.dat").write_bytes(b"not selected")
    assert cli.main(["init"]) == 0
    before = Path("mona.toml").read_bytes()

    assert cli.main(["add", "local", LEFT, RIGHT, "--name", "sample"]) == 1
    assert "Not a regular file" in capsys.readouterr().err
    assert Path("mona.toml").read_bytes() == before
    assert not Path("mona.lock").exists()
