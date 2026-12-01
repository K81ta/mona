import hashlib
import shutil
from pathlib import Path

import pytest
import tomlkit

from mona import cli, models


@pytest.fixture
def project(tmp_path, monkeypatch):
    project = tmp_path / "first"
    project.mkdir()
    monkeypatch.chdir(project)
    assert cli.main(["init"]) == 0
    return project


def test_local_workflow_requires_explicit_acceptance(project, capsys):
    assert cli.main(["add", "local", "sample", "sample.fq.gz"]) == 0
    assert cli.main(["lock"]) == 1
    assert not Path("mona.lock").exists()
    sample = Path("sample.fq.gz")
    sample.write_bytes(b"AAA")
    assert cli.main(["lock"]) == cli.main(["install"]) == 0
    lock = Path("mona.lock")
    original = lock.read_bytes()
    sample.write_bytes(b"TTT")
    assert cli.main(["lock"]) == 0
    assert cli.main(["install"]) == 1
    assert "sample.fq.gz" in capsys.readouterr().err
    assert lock.read_bytes() == original
    assert cli.main(["lock", "--refresh", "sample"]) == 0
    assert cli.main(["install"]) == 0
    sample.unlink()
    assert cli.main(["install"]) == 1
    assert not Path("data").exists()


def test_lock_download_once_then_verify_fresh_project(project, monkeypatch):
    wire = b"original archive"
    requests = []

    def transfer(targets, work, jobs):
        for file, target in targets:
            requests.append(file["url"])
            target.write_bytes(wire)

    monkeypatch.setattr(cli.fetcher, "_transfer", transfer)
    url = "ftp://example.org/archive/genes.gz"
    assert cli.main(["add", "url", "genes", url]) == 0
    assert not requests and not Path("mona.lock").exists()
    assert cli.main(["lock", "--offline"]) == 1
    assert not requests
    assert cli.main(["lock"]) == 0
    assert requests == [url]
    lock = Path("mona.lock")
    original = lock.read_bytes()
    file = models.read_lock(lock)["packages"][0]["files"][0]
    assert file["checksum"] == "sha256:" + hashlib.sha256(wire).hexdigest()
    assert Path("data", file["path"]).read_bytes() == wire
    assert cli.main(["install"]) == 0
    assert requests == [url]
    assert not list(Path("data/.tmp").glob("*.json"))

    other = project.parent / "collaborator"
    other.mkdir()
    for path in (lock, Path("mona.toml")):
        shutil.copy(path, other / path)
    monkeypatch.chdir(other)
    wire = b"X" * len(wire)
    assert cli.main(["install"]) == 1
    assert not Path("data", file["path"]).exists()
    assert lock.read_bytes() == original
    assert requests == [url, url]


def test_unpinned_source_never_adopts_destination(project, monkeypatch):
    calls = []
    def transfer(targets, work, jobs):
        for file, archive in targets:
            calls.append(file["url"])
            archive.write_bytes(b"source")
    monkeypatch.setattr(cli.fetcher, "_transfer", transfer)
    assert cli.main(["add", "url", "custom", "https://example.org/query", "--filename", "reads"]) == 0
    final = Path("data/custom/reads")
    final.parent.mkdir(parents=True)
    final.write_bytes(b"edited")
    assert cli.main(["lock"]) == 1
    assert calls == ["https://example.org/query"]
    assert not Path("mona.lock").exists()
    assert final.read_bytes() == b"edited"


@pytest.mark.parametrize("args", [
    ["url", "x", "ftps://example.org/x"], ["url", "x", "sftp://example.org/x"],
    ["url", "x", "https://alice:password@example.org/x"],
    ["url", "x", "https://example.org/", "--filename", "../outside"],
    ["local", "x", "../outside"],
])
def test_invalid_source_fails_on_add(project, args):
    original = Path("mona.toml").read_bytes()
    assert cli.main(["add", *args]) == 2
    assert Path("mona.toml").read_bytes() == original


def v1_project(weak):
    Path("mona.toml").write_text('version = 1\n# my note\n[reference.ref]\nprovider="ensembl"\nextract=true\n')
    package = {
        "name": "ref", "category": "reference", "provider": "ensembl",
        "spec": {"provider": "ensembl", "extract": True},
        "files": [{"path": "ref/sample", "filename": "sample.gz", "url": "https://example.org/old.gz",
                   "extract": True, "size_bytes": 4}],
    }
    if not weak:
        package["files"][0]["checksum"] = "md5:" + hashlib.md5(b"wire").hexdigest()
    Path("mona.lock").write_text(tomlkit.dumps({"lock_version": 1, "directory": "data", "packages": [package]}))
    old_file = Path("data/ref/sample")
    old_file.parent.mkdir(parents=True)
    old_file.write_bytes(b"prior output")


@pytest.mark.parametrize("weak", [True, False])
def test_migrate_preserves_v1_selection_and_old_file(project, monkeypatch, capsys, weak):
    v1_project(weak)
    urls = []
    def transfer(targets, work, jobs):
        for file, archive in targets:
            urls.append(file["url"])
            archive.write_bytes(b"wire")
    monkeypatch.setattr(cli.fetcher, "_transfer", transfer)
    assert cli.main(["install"]) == 2
    assert cli.main(["migrate"]) == 0
    assert "ref/sample -> ref/sample.gz" in capsys.readouterr().err
    assert "# my note" in Path("mona.toml").read_text()
    assert urls == (["https://example.org/old.gz"] if weak else [])
    assert cli.main(["install"]) == 0
    assert urls == ["https://example.org/old.gz"]
    assert Path("data/ref/sample.gz").read_bytes() == b"wire"
    assert Path("data/ref/sample").read_bytes() == b"prior output"
    assert models.read_lock(Path("mona.lock"))["lock_version"] == 2


def test_migrate_resumes_between_replacements(project, monkeypatch):
    v1_project(False)
    replace = cli.os.replace
    with monkeypatch.context() as patch:
        def fail(staged, destination):
            if destination.name == "mona.lock":
                raise OSError("full disk")
            replace(staged, destination)
        patch.setattr(cli.os, "replace", fail)
        assert cli.main(["migrate"]) == 1
    assert models.read_manifest(Path("mona.toml"))["version"] == 2
    assert cli.main(["migrate"]) == 0
    assert models.read_lock(Path("mona.lock"))["packages"][0]["files"][0]["path"] == "ref/sample.gz"


def test_local_and_url_cannot_claim_same_destination(project):
    path = Path("data/ref/input")
    path.parent.mkdir(parents=True)
    path.write_bytes(b"sample")
    assert cli.main(["add", "local", "custom", str(path)]) == 0
    assert cli.main(["add", "url", "ref", "https://example.org/input"]) == 0
    assert cli.main(["lock"]) == 2
    assert not Path("mona.lock").exists()
    assert path.read_bytes() == b"sample"


def test_changed_local_path_requires_refresh(project):
    for name in ("sample1", "sample2"):
        Path(name).write_text(name)
    assert cli.main(["add", "local", "sample", "sample1"]) == 0
    assert cli.main(["lock"]) == 0
    manifest = Path("mona.toml")
    manifest.write_text(manifest.read_text().replace("sample1", "sample2"))
    original = Path("mona.lock").read_bytes()
    assert cli.main(["lock"]) == 2
    assert Path("mona.lock").read_bytes() == original
    assert cli.main(["lock", "--refresh", "sample"]) == 0
    assert cli.main(["install"]) == 0
