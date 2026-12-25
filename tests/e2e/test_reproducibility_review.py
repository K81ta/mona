"""CLI regressions for current archive evidence and nonvacuous public assurance."""

import tempfile
from pathlib import Path

import httpx
import pytest

from mona.core.models import BsdChecksum, Content
from mona.core.snapshot import read_snapshot


def _ok(cli, *args):
    code, result = cli(*args)
    assert code == 0, result
    return result


def test_ensembl_checksum_change_replaces_stale_acquisition_but_keeps_prior_snapshot(tmp_path, mona_cli, mona_origin):
    host = "ftp.ensembl.org"
    release = "/pub/release-116"
    member = "fasta/felis_catus/dna/Felis_catus.F.catus_Fca126_mat1.0.dna.toplevel.fa.gz"
    body_path = f"{release}/{member}"
    inventory = body_path.rsplit("/", 1)[0] + "/CHECKSUMS"
    fixtures = Path(__file__).resolve().parents[1] / "fixtures/sources/references"
    catalogue = (fixtures / "ensembl_numbered.tsv").read_bytes()
    mona_origin.body_hosts.add(host)
    mona_origin.metadata_routes["GET", host, f"{release}/species_EnsemblVertebrates.txt"] = (
        lambda _: httpx.Response(200, content=catalogue)
    )
    mona_origin.metadata_routes["GET", host, inventory] = lambda _: httpx.Response(
        200, text=f'{mona_origin.payloads[body_path][0]} 1 {body_path.rsplit("/", 1)[1]}\n'
    )
    mona_origin.metadata_routes["GET", host, f"{release}/fasta/second_cat/dna/CHECKSUMS"] = (
        lambda _: httpx.Response(404)
    )

    def acquire(project, *options):
        _ok(mona_cli, "init", project)
        _ok(mona_cli, "--project", project, "add", "ensembl:felis_catus", "--release", "116", "--member", member)
        result = _ok(mona_cli, "--project", project, "sync", *options)
        return read_snapshot(project / "inputs.mona.json"), result

    mona_origin.payloads[body_path] = b"A"
    historical = tmp_path / "historical"
    first_snapshot, first = acquire(historical)
    first_input, = first_snapshot.inputs
    assert first_input.content == Content.from_bytes(b"A")
    assert first_input.sources[0].bsd_checksum == BsdChecksum(65, 1)
    assert first["summary"]["received_bytes"] == 1
    mona_origin.payloads[body_path] = b"B"

    warm, warm_result = acquire(tmp_path / "warm")
    cold, cold_result = acquire(tmp_path / "cold", "--no-cache")
    again, warm_b = acquire(tmp_path / "already-current")
    assert warm == cold == again
    updated, = warm.inputs
    assert updated.content == Content.from_bytes(b"B")
    assert updated.sources[0].bsd_checksum == BsdChecksum(66, 1)
    assert warm_result["summary"]["received_bytes"] == cold_result["summary"]["received_bytes"] == 1
    assert warm_b["summary"]["received_bytes"] == 0

    restored_dir = tmp_path / "restored"
    _ok(mona_cli, "restore", historical / "inputs.mona.json", "--target", restored_dir, "--offline")
    assert (restored_dir / first_input.path).read_bytes() == b"A"
    assert read_snapshot(historical / "inputs.mona.json") == first_snapshot
    assert mona_origin.body_calls == {body_path: 3}


@pytest.mark.parametrize("selection", ["named", "excluded"])
def test_public_verification_rejects_empty_scope_without_provider_requests(tmp_path, mona_cli, mona_origin, selection):
    project = tmp_path / "project"
    _ok(mona_cli, "init", project)
    mona_origin.payloads["/data"] = b"independent public body"
    _ok(mona_cli, "--project", project, "add", mona_origin.url + "/data", "--key", "data")
    _ok(mona_cli, "--project", project, "selection", "create", "empty")
    _ok(mona_cli, "--project", project, "sync")
    definition = project / "inputs.mona.json"
    snapshot = read_snapshot(definition)
    options = ("--selection", "empty") if selection == "named" else (
        "--input", "data", "--exclude-input", "data",
    )
    bodies, metadata = mona_origin.body_calls.copy(), mona_origin.metadata_calls.copy()

    code, verified = mona_cli("verify-public", definition, *options, "--details")
    assert code == 1 and verified["status"] == "failed"
    assert {row["code"] for row in verified["diagnostics"]} == {"invalid_selection"}
    summary = verified["summary"]
    assert (summary["snapshot_id"], summary["dataset_id"]) == (snapshot.snapshot_id, snapshot.dataset_id)
    assert summary["publicly_restored"] is False
    assert summary["expected_download_bytes"] == summary["received_bytes"] == 0
    assert summary["source_count"] == summary["content_count"] == 0

    code, planned = mona_cli("verify-public", definition, *options, "--dry-run")
    assert code == 1 and planned["status"] == "failed"
    assert planned["summary"]["expected_download_bytes"] == 0
    assert {row["code"] for row in planned["diagnostics"]} == {"invalid_selection"}
    assert mona_origin.body_calls == bodies and mona_origin.metadata_calls == metadata


@pytest.mark.parametrize("temp_alias", [False, True], ids=["canonical-temp", "aliased-temp"])
def test_zero_byte_public_content_requires_independent_get(tmp_path, mona_cli, mona_origin, monkeypatch, temp_alias):
    project = tmp_path / "project"
    _ok(mona_cli, "init", project)
    mona_origin.payloads["/zero"] = b""
    _ok(mona_cli, "--project", project, "add", mona_origin.url + "/zero", "--key", "zero")
    _ok(mona_cli, "--project", project, "sync")
    definition = project / "inputs.mona.json"
    pinned, = read_snapshot(definition).inputs
    assert pinned.content == Content.from_bytes(b"")
    if temp_alias:
        private_temp = tmp_path / "private-temp"
        private_temp.mkdir()
        system_temp = tmp_path / "system-temp"
        system_temp.symlink_to(private_temp, target_is_directory=True)
        monkeypatch.setattr(tempfile, "tempdir", str(system_temp))
    before = mona_origin.body_calls["/zero"]
    verified = _ok(mona_cli, "verify-public", definition, "--max-download-bytes", "0", "--details")
    assert mona_origin.body_calls["/zero"] == before + 1
    summary = verified["summary"]
    assert summary["publicly_restored"] is True and summary["received_bytes"] == 0
    assert summary["content_count"] == summary["source_count"] == 1
    source, = (row for row in verified["details"]["items"] if row["kind"] == "source")
    assert source["status"] == "verified"
