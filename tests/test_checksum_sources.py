import hashlib

import pytest

from mona import cli, fetcher, models, planner


FTP = "ftp://example.org/download"
PAYLOAD = b"expected bytes"
SHA256 = "sha256:" + hashlib.sha256(PAYLOAD).hexdigest()
MD5 = "md5:" + hashlib.md5(PAYLOAD).hexdigest()


def test_cli_declared_checksum_verifies_transfer_without_rewriting_lock(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["init"]) == 0
    assert cli.main(["add", "url", FTP, "--checksum", "sha256:" + SHA256[7:].upper(), "--name", "remote"]) == 0
    manifest = models.read_manifest(tmp_path / "mona.toml")
    assert manifest["url"]["remote"]["checksum"] == SHA256
    lock_path = tmp_path / "mona.lock"
    entry = models.read_lock(lock_path)["datasets"]["remote"]
    assert entry["spec"]["checksum"] == SHA256
    assert entry["files"] == [{"path": "data/remote/download", "checksum": SHA256, "checksum_source": "user-declared"}]
    locked_bytes = lock_path.read_bytes()
    locked_time = lock_path.stat().st_mtime_ns

    payload = b"wrong bytes"

    def download(url, archive, record, stop):
        assert url == FTP
        assert record["checksum"] == SHA256
        archive.write_bytes(payload)

    monkeypatch.setattr(fetcher, "_download", download)
    final = tmp_path / "data/remote/download"
    assert cli.main(["install"]) == 1
    assert f"Checksum mismatch for data/remote/download: expected {SHA256}" in capsys.readouterr().err
    assert not final.exists()
    assert not list((tmp_path / ".mona").iterdir())

    payload = PAYLOAD
    assert cli.main(["install"]) == 0
    assert cli.main(["install", "--check"]) == 0
    assert final.read_bytes() == payload
    assert (lock_path.read_bytes(), lock_path.stat().st_mtime_ns) == (locked_bytes, locked_time)


def test_lock_resolves_manifest_checksum_and_rejects_inconsistent_file_record(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "mona.toml").write_text(f'version = 3\n[url.remote]\nurl = "{FTP}"\nchecksum = "{MD5}"\n')
    assert cli.main(["lock"]) == 0
    lock = models.read_lock(tmp_path / "mona.lock")
    file = lock["datasets"]["remote"]["files"][0]
    assert file["checksum"] == MD5
    assert file["checksum_source"] == "user-declared"
    file["checksum"] = SHA256
    with pytest.raises(models.SpecError, match="locked checksum disagrees with the declared checksum"):
        models.validate_lock(lock)
    file["checksum"] = MD5
    file["checksum_source"] = "provider-published"
    with pytest.raises(models.SpecError, match="must have a user-declared checksum_source"):
        models.validate_lock(lock)
    del file["checksum_source"]
    with pytest.raises(models.SpecError, match="must have a user-declared checksum_source"):
        models.validate_lock(lock)


@pytest.mark.parametrize(("file", "error"), [
    ({"checksum_source": "provider-published"}, "checksum_source requires a checksum"),
    ({"checksum": MD5, "checksum_source": "first-acquisition"}, "requires SHA-256"),
    ({"checksum": SHA256, "checksum_source": "user-declared"}, "requires a checksum in the URL declaration"),
    ({"checksum": SHA256, "checksum_source": "local-measurement"}, "invalid for url"),
    ({"checksum": SHA256, "checksum_source": "unknown"}, "checksum_source must be one of"),
])
def test_lock_rejects_contradictory_checksum_source(file, error):
    lock = {"lock_version": 3, "directory": "data", "datasets": {"remote": {
        "category": "url", "spec": {"url": FTP},
        "files": [{"path": "data/remote/download", **file}],
    }}}
    with pytest.raises(models.SpecError, match=error):
        models.validate_lock(lock)


@pytest.mark.parametrize("invalid", ["sha1:" + "a" * 40, "md5:123", "sha256:" + "z" * 64, MD5[4:]])
def test_bad_declared_digest_fails_before_io(tmp_path, monkeypatch, invalid, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["init"]) == 0
    manifest = tmp_path / "mona.toml"
    before = manifest.read_bytes()

    def unexpected(*args, **kwargs):
        pytest.fail("invalid declaration should not invoke metadata resolution")

    monkeypatch.setattr(cli.direct, "resolve_url", unexpected)
    assert cli.main(["add", "url", FTP, "--checksum", invalid, "--name", "remote"]) == 2
    assert "expected md5: (32 hex digits) or sha256: (64 hex digits)" in capsys.readouterr().err
    assert manifest.read_bytes() == before
    assert not (tmp_path / "mona.lock").exists()


def test_lock_records_provenance_for_local_measurement(tmp_path):
    (tmp_path / "input.dat").write_bytes(PAYLOAD)
    manifest = {"version": 3, "local": {"input": {"path": "input.dat"}}}

    def resolve(category, name, spec):
        return {"files": [fetcher.local_identity(tmp_path, spec["path"])]}

    lock = planner.plan(manifest, None, resolve, project=tmp_path)
    assert lock["datasets"]["input"]["files"][0] == {
        "path": "input.dat", "size_bytes": len(PAYLOAD), "checksum": SHA256, "checksum_source": "local-measurement",
    }


@pytest.mark.parametrize("legacy", [False, True])
def test_kept_archive_digest_preserves_its_source_or_legacy_absence(legacy):
    manifest = {"version": 3, "reads": {"sample": {"accession": "ERR1"}}}

    def resolve(category, name, spec):
        return {"files": [{"run": "ERR1", "archive": "ena", "member": "reads.fq", "size_bytes": 8, "bsd_sum": [7, 1]}]}

    before = planner.plan(manifest, None, resolve)
    file = before["datasets"]["sample"]["files"][0]
    file["checksum"] = SHA256
    if not legacy:
        file["checksum_source"] = "first-acquisition"
    assert models.loads_lock(models.dump_lock(before)) == before
    messages = []
    after = planner.plan(manifest, before, resolve, refresh=["sample"], report=messages.append)
    assert messages == []
    assert after == before
    assert models.serialize_lock(after) == models.dump_lock(before)


def test_archive_refresh_drops_invalidated_pin_and_records_new_provider_digest():
    manifest = {"version": 3, "reads": {"sample": {"accession": "ERR1"}}}
    record = {"run": "ERR1", "archive": "ena", "member": "reads.fq", "size_bytes": 8}

    def resolve(category, name, spec):
        return {"files": [record]}

    before = planner.plan(manifest, None, resolve)
    file = before["datasets"]["sample"]["files"][0]
    file.update(checksum=SHA256, checksum_source="first-acquisition")
    record["size_bytes"] += 1
    messages = []
    after = planner.plan(manifest, before, resolve, refresh=["sample"], report=messages.append)
    unpinned = after["datasets"]["sample"]["files"][0]
    assert "checksum" not in unpinned and "checksum_source" not in unpinned
    assert any("content digest needs pinning" in message for message in messages)

    record["checksum"] = MD5
    updated = planner.plan(manifest, after, resolve, refresh=["sample"])["datasets"]["sample"]["files"][0]
    assert updated["checksum"] == MD5
    assert updated["checksum_source"] == "provider-published"


def test_unrelated_registration_preserves_v3_hash_without_source(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "mona.toml").write_text(f'version = 3\n[url.legacy]\nurl = "{FTP}"\n')
    legacy = {
        "category": "url", "spec": {"url": FTP},
        "files": [{"path": "data/legacy/download", "checksum": SHA256}],
    }
    lock_path = tmp_path / "mona.lock"
    lock_path.write_text(models.dump_lock({"lock_version": 3, "directory": "data", "datasets": {"legacy": legacy}}))
    assert cli.main(["add", "url", FTP, "--checksum", MD5, "--name", "new"]) == 0
    assert models.read_lock(lock_path)["datasets"]["legacy"] == legacy
