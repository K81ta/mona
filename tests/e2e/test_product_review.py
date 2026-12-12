"""CLI regressions for the independent product review."""

import json

import httpx
import pytest
from lifecycle_fixtures import gencode_archive, invoke, project_cli, snapshot
from test_workflows_acceptance import _mixed_archive

from mona.core.intent import read_intent
from mona.core.snapshot import read_snapshot
from mona.sources.archives import ensembl


def _local_definition(tmp_path, mona_cli, root_name, paths):
    root = tmp_path / root_name
    invoke(mona_cli, "init", root)
    command = project_cli(mona_cli, root)
    for path, payload in paths.items():
        destination = root / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(payload)
        command("add", f"local:{path}")
    command("sync", "--offline")
    return root, command


def test_compare_scope_resolves_both_sides_and_blocks_out_of_scope_apply(tmp_path, mona_cli):
    lab, upstream = _local_definition(tmp_path, mona_cli, "lab", {"a.txt": b"A", "b.txt": b"B"})
    study = tmp_path / "study"
    invoke(mona_cli, "init", study)
    local = project_cli(mona_cli, study)
    local("import", lab, "--prefix", "imported", "--apply", "--offline")
    for label in ("a", "b"):
        upstream("selection", "create", f"upstream-{label}", f"path:{label}.txt")
    upstream("selection", "create", "empty")
    upstream("sync", "--offline")
    before = snapshot(study)
    ids = {row.path: row.id for row in before.inputs}
    for path in ("a.txt", "imported/a.txt"):
        result = local("import", "compare", lab, "--path", path, "--offline", "--details")
        assert {row["target_input_id"] for row in result["details"]["items"]} == {ids["imported/a.txt"]}
        assert sum(result["summary"]["counts"].values()) == len(result["details"]["items"])
    empty = local("import", "compare", lab, "--selection", "empty", "--offline", "--details")
    assert empty["details"]["items"] == [] and empty["summary"]["counts"] == {}
    no_change = local("import", "compare", lab, "--selection", "empty", "--apply", "--offline")
    assert no_change["summary"]["applied"] is False
    excluded = local("compare-import", lab, "--path", "a.txt", "--exclude-input", "path:imported/a.txt", "--details")
    assert excluded["details"]["items"] == []
    b_key = f"{ids['imported/b.txt']}#selections"
    for flag in ("--take-upstream", "--keep-local"):
        failure = local("import", "compare", lab, "--path", "a.txt", flag, b_key, "--apply", state="failed")
        assert failure["diagnostics"][0]["code"] == "invalid_argument"
        assert snapshot(study) == before
    local("compare-import", lab, "--selection", "upstream-b", "--take-upstream", b_key, "--apply", "--offline")
    adopted = {selection.name: selection.members for selection in snapshot(study).selections}
    assert adopted["upstream-b"] == (ids["imported/b.txt"],)
    assert "upstream-a" not in adopted


def test_search_exposes_archive_read_evidence_without_transfer(mona_cli, mona_origin, tmp_path):
    _mixed_archive(mona_origin)
    report = invoke(mona_cli, "search", "ena:PRJNA900", "--details", state="partial")
    rows = [row for row in report["details"]["items"] if row["accession"] == "SRR901"]
    assert {row["read_role"] for row in rows} == {"R1", "R2", "unpaired"}
    assert {row["library_layout"] for row in rows} == {"paired_end"}
    assert any(row["read_role_basis"] == "archive_metadata" for row in rows)
    assert all(row["evidence"]["checksums"][0]["basis"] == "current_upstream" for row in rows)
    assert len({row["pair_key"] for row in rows if row["read_role"] in {"R1", "R2"}}) == 1
    assert not mona_origin.body_calls
    plain = invoke(mona_cli, "search", "reads:SRR901", "--provider", "ena")
    assert all("metadata" not in row for row in plain["details"]["items"])
    saved = tmp_path / "search.json"
    invoke(mona_cli, "search", "SRR901", "--provider", "ena", "--save-report", saved)
    stored = json.loads(saved.read_text())
    assert {row["read_role"] for row in stored["details"]["items"]} == {"R1", "R2", "unpaired"}
    _, human = mona_cli("search", "SRR901", "--provider", "ena", "--details", json_mode=False)
    assert "library_layout=paired_end" in human.out
    assert "read_role=R1" in human.out
    assert not mona_origin.body_calls


def test_reads_override_is_available_for_add_and_concrete_conflicts_fail(tmp_path, mona_cli, mona_origin):
    _mixed_archive(mona_origin)
    study = tmp_path / "study"
    invoke(mona_cli, "init", study)
    command = project_cli(mona_cli, study)
    command("add", "reads:srr901", "--provider", "ena")
    request, = read_intent(study / "mona.toml").requests
    assert (request.provider, request.accession) == ("ena", "SRR901")
    command("search", "ena:SRR901", "--provider", "reads")
    for verb in ("search", "add"):
        result = command(verb, "ena:SRR901", "--provider", "ncbi", state="failed")
        assert result["diagnostics"][0]["code"] == "invalid_argument"
    assert not mona_origin.body_calls


def test_search_exposes_reference_build_bsd_blocks_and_unknown_size(mona_cli, mona_origin):
    base = f"{ensembl.FTP}/release-116"
    mona_origin.metadata_replies["GET", f"{base}/species_EnsemblVertebrates.txt"] = httpx.Response(
        200, text=("#name\tspecies\ttaxonomy_id\tassembly\tassembly_accession\n"
                   "Cat\tfelis_catus\t9685\tF.catus.p4\tGCA_123456789.1\n"),
    )
    mona_origin.metadata_replies["GET", f"{base}/fasta/felis_catus/dna/CHECKSUMS"] = httpx.Response(
        200, text="12345 2 Felis_catus.F.catus.dna.toplevel.fa.gz\n",
    )
    report = invoke(mona_cli, "search", "ensembl:felis_catus", "--release", "116", "--details")
    row, = report["details"]["items"]
    assert row["metadata"]["assembly"] == "F.catus.p4"
    assert row["metadata"]["assembly_accession"] == "GCA_123456789.1"
    assert row["metadata"]["release"] == "116"
    assert row["size"] is None
    assert row["evidence"]["bsd_checksum"] == {"checksum": 12345, "blocks": 2}
    assert row["evidence"]["checksums"] == [] and not mona_origin.body_calls
    gencode_archive(mona_origin)
    annotation = invoke(mona_cli, "search", "gencode:v46", "--include", "*.gtf.gz", "--details")
    row, = annotation["details"]["items"]
    assert row["metadata"]["version"] == "v46"
    assert row["metadata"]["assembly"] == "GRCh38.p14"
    assert not mona_origin.body_calls


@pytest.mark.parametrize("single_file", [False, True])
def test_explicit_project_owns_adopted_subtree_metadata(tmp_path, mona_cli, mona_origin, single_file):
    study = tmp_path / "study"
    invoke(mona_cli, "init", study)
    raw = study / "raw"
    raw.mkdir()
    read = raw / "r.fastq"
    read.write_bytes(b"@read\nAC\n+\nII\n")
    (study / "excluded.txt").write_bytes(b"outside the scan operand")
    inode = read.stat().st_ino
    result = project_cli(mona_cli, study)(
        "adopt", read if single_file else raw, "--as-local", "raw/r.fastq", "--apply", "--offline", "--details",
    )
    assert result["summary"]["input_count"] == 1
    assert result["details"]["items"][0]["path"] == "raw/r.fastq"
    assert not (raw / "mona.toml").exists() and not (raw / "inputs.mona.json").exists()
    assert snapshot(study).inputs[0].path == "raw/r.fastq"
    assert read_intent(study / "mona.toml").requests[0].path == "raw/r.fastq"
    assert read.stat().st_ino == inode
    assert not mona_origin.body_calls


def test_explicit_adoption_cannot_escape_project_or_follow_ancestor_link(tmp_path, mona_cli):
    study = tmp_path / "study"
    invoke(mona_cli, "init", study)
    outside = tmp_path / "outside"
    child = outside / "child"
    child.mkdir(parents=True)
    (child / "private.txt").write_bytes(b"sample")
    (study / "link").symlink_to(outside, target_is_directory=True)
    for operand in (child, study / "link" / "child"):
        failure = project_cli(mona_cli, study)("adopt", operand, "--apply", "--offline", state="failed")
        assert failure["diagnostics"][0]["code"] == "invalid_path"
        assert not (study / "inputs.mona.json").exists()
        assert not (child / "inputs.mona.json").exists()


def test_import_checks_preexisting_file_and_prefix_before_recording(tmp_path, mona_cli):
    lab, _ = _local_definition(tmp_path, mona_cli, "lab", {"input.txt": b"AAAA"})
    study = tmp_path / "study"
    invoke(mona_cli, "init", study)
    occupied = study / "input.txt"
    occupied.write_bytes(b"BBBB")
    command = project_cli(mona_cli, study)
    before = (study / "mona.toml").read_bytes()
    for apply in ((), ("--apply",)):
        failure = command("import", lab, "--details", *apply, "--offline", state="failed")
        assert failure["diagnostics"][0]["code"] == "path_conflict"
        assert not (study / "inputs.mona.json").exists()
        assert (study / "mona.toml").read_bytes() == before
    preview = command("import", lab, "--prefix", "paper", "--offline", "--details")
    assert preview["summary"]["reusable_destination_count"] == 0
    command("import", lab, "--prefix", "paper", "--apply", "--offline")
    assert snapshot(study).inputs[0].path == "paper/input.txt"
    assert occupied.read_bytes() == b"BBBB"


@pytest.mark.parametrize("conflict", ["parent", "symlink"])
def test_import_blocks_unsafe_destination_ancestors(tmp_path, mona_cli, conflict):
    lab, _ = _local_definition(tmp_path, mona_cli, "lab", {"folder/input.txt": b"data"})
    study = tmp_path / "study"
    invoke(mona_cli, "init", study)
    if conflict == "parent":
        (study / "folder").write_text("occupied")
    else:
        (study / "folder").symlink_to(lab / "folder", target_is_directory=True)
    result = project_cli(mona_cli, study)("import", lab, "--offline", "--apply", state="failed")
    assert result["diagnostics"][0]["code"] == "path_conflict"
    assert not (study / "inputs.mona.json").exists()


def test_import_project_directory_pins_expected_id_and_reuses_verified_destination(tmp_path, mona_cli):
    lab, _ = _local_definition(tmp_path, mona_cli, "lab", {"input.txt": b"identical"})
    study = tmp_path / "study"
    invoke(mona_cli, "init", study)
    destination = study / "input.txt"
    destination.write_bytes(b"identical")
    inode = destination.stat().st_ino
    command = project_cli(mona_cli, study)
    expected = snapshot(lab).snapshot_id
    failure = command("import", lab, "--expected-snapshot-id", "snapshot:sha256:" + "0" * 64,
                      "--apply", "--offline", state="failed")
    assert failure["diagnostics"][0]["code"] == "identity_mismatch"
    assert not (study / "inputs.mona.json").exists()
    preview = command("import", lab, "--expected-snapshot-id", expected, "--offline", "--details")
    assert preview["summary"]["source_snapshot_id"] == expected
    assert preview["summary"]["reusable_destination_count"] == 1
    matched, = (row for row in preview["details"]["items"] if row["kind"] == "reuse")
    assert matched["field"] == "workspace.destination"
    command("import", lab, "--expected-snapshot-id", expected, "--apply", "--offline")
    assert destination.stat().st_ino == inode


def test_publication_reports_none_partial_and_full_rebinding_coverage(tmp_path, mona_cli, mona_origin):
    study, command = _local_definition(tmp_path, mona_cli, "study", {"a.txt": b"A", "b.txt": b"B"})
    local = tmp_path / "redacted.mona.json"
    redacted = command("publish", "--redact", "requests.keys", "--apply", "--output", local, "--offline")
    assert redacted["summary"]["verification_scope"] == "none"
    assert redacted["summary"]["verified_rebinding_source_count"] == 0
    args = ("publish", "--redact", "requests.keys", "--apply", "--output", tmp_path / "human.mona.json", "--offline")
    code, human = mona_cli(*args, "--project", study, json_mode=False)
    assert code == 0 and "Wrote the publication Snapshot." in human.out and "verified" not in human.out
    assert not mona_origin.body_calls
    assert all(item.sources[0].provider == "local" for item in read_snapshot(local).inputs)
    failed = invoke(mona_cli, "verify-public", local, "--offline", state="failed")
    assert failed["summary"]["publicly_restored"] is False
    mona_origin.payloads.update({"/a": b"A", "/b": b"B"})
    bind_a = f"a.txt={mona_origin.url}/a"
    bind_b = f"b.txt={mona_origin.url}/b"
    partial = command("publish", "--rebind", bind_a, "--apply", "--output", tmp_path / "partial.mona.json")
    assert partial["summary"]["verification_scope"] == "rebindings"
    assert partial["summary"]["verified_rebinding_source_count"] == 1
    full = command("publish", "--rebind", bind_a, "--rebind", bind_b, "--apply", "--output", tmp_path / "full.mona.json")
    assert full["summary"]["verification_scope"] == "full_output"
    assert full["summary"]["verified_rebinding_source_count"] == 2
