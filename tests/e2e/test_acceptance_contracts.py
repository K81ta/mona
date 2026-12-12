"""Acceptance tests for the CLI output contract and private data handling."""

import base64
import json
import shutil
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from lifecycle_fixtures import STUDY, sequencing_archive

from mona.contracts.cli import loads_envelope
from mona.core.models import Content, Source
from mona.core.snapshot import read_snapshot, write_snapshot

_ENA_REPORT = ("GET", "www.ebi.ac.uk", "/ena/portal/api/filereport")


def test_at35_human_and_json_agree_for_real_archive_outcomes(
    tmp_path, mona_cli, mona_origin
):
    rows = sequencing_archive(mona_origin, 1)
    retained = dict(rows[0])
    malformed = retained | {"run_accession": "ERR99000002", "fastq_md5": "unusable"}
    for state, expected_exit, response_status, response_rows, count, diagnostic in (
        ("success", 0, 200, [retained], 1, None),
        ("failed", 1, 404, [], 0, "target_not_found"),
        ("partial", 3, 200, [retained, malformed], 1, "source_unverified"),
        ("unknown", 5, 503, [], 0, "source_unverified"),
    ):

        def report(_request, *, status=response_status, payload=response_rows):
            return httpx.Response(status, json=payload)

        mona_origin.metadata_routes[_ENA_REPORT] = report
        args = ("--project", tmp_path, "search", f"ena:{STUDY}", "--details")
        human_exit, human = mona_cli(*args, json_mode=False)
        machine_exit, machine = mona_cli(*args)
        envelope = loads_envelope(json.dumps(machine))
        assert human_exit == machine_exit == envelope.exit_status == expected_exit
        assert envelope.status == state
        output = human.out if expected_exit == 0 else human.err
        assert output.startswith(
            f"{state.capitalize()}: Found {count} distribution(s).\n"
        )
        assert (human.err if expected_exit == 0 else human.out) == ""
        assert machine["summary"]["distributions"] == count
        if count:
            assert (
                machine["details"]["items"][0]["accession"] == retained["run_accession"]
            )
        if diagnostic:
            matching = [
                item for item in envelope.diagnostics if item.code.value == diagnostic
            ]
            assert matching
            assert all(
                item.message in output and item.code.value in output
                for item in matching
            )
        else:
            assert not envelope.diagnostics
    assert len(mona_origin.metadata_calls) == 1
    assert not mona_origin.body_calls


def test_at37_local_content_requires_explicit_pool_publication_and_credentials_are_rejected(
    tmp_path,
    mona_cli,
    mona_origin,
    caplog,
):
    project = tmp_path / "study"
    pool = tmp_path / "shared"
    consumer = tmp_path / "external"
    pool.mkdir()
    private = b"non-public survey data"
    secret = "synthetic-credential-62ddb869"

    def run(*args, **kwargs):
        code, result = mona_cli(*args, **kwargs)
        assert (code, result["status"]) == (0, "success"), result
        return result

    run("pool", "add", "lab", pool)
    run("init", project)
    path = project / "research.tsv"
    path.write_bytes(private)
    run("--project", project, "add", "local:research.tsv")
    run("--project", project, "sync")
    run("register", path, "--root", project)
    local = read_snapshot(project / "inputs.mona.json")
    assert local.inputs[0].content == Content.from_bytes(private)
    assert all(source.provider == "local" for source in local.inputs[0].sources)
    assert not list(pool.iterdir())
    assert not mona_origin.body_calls and not mona_origin.metadata_calls

    preview = run("pool", "update", "lab", path, "--details")
    assert preview["summary"]["files"] == 1 and preview["summary"]["applied"] is False
    assert not list(pool.iterdir())

    before = (project / "mona.toml").read_bytes()
    for url in (
        f"https://u:{secret}@archive.example.org/reads",
        f"{mona_origin.url}/reads?access_token={secret}",
        f"{mona_origin.url}/reads?X-Amz-Signature={secret}",
    ):
        args = ("--project", project, "add", url, "--key", "new", "--details")
        code, machine = mona_cli(*args)
        human_code, human = mona_cli(*args, json_mode=False)
        assert code == human_code == 2 and machine["status"] == "failed"
        assert machine["diagnostics"][0]["code"] == "invalid_argument"
        assert secret not in json.dumps(machine) + human.out + human.err
        publish = (
            "publish",
            project / "inputs.mona.json",
            "--rebind",
            f"research.tsv={url}",
            "--output",
            tmp_path / "publish.mona.json",
            "--apply",
        )
        code, machine = mona_cli(*publish)
        assert code != 0 and machine["status"] == "failed"
        assert secret not in json.dumps(machine)
    assert not (tmp_path / "publish.mona.json").exists()
    assert (project / "mona.toml").read_bytes() == before
    assert read_snapshot(project / "inputs.mona.json") == local
    assert secret not in caplog.text
    assert not mona_origin.body_calls and not mona_origin.metadata_calls
    assert not list(pool.iterdir())

    applied = run("pool", "update", "lab", path, "--apply")
    assert applied["summary"]["applied"] is True
    assert (pool / ".mona-pool.json").is_file()
    restored = run(
        "restore",
        project / "inputs.mona.json",
        "--target",
        consumer,
        "--offline",
        "--no-cache",
        "--details",
    )
    assert restored["summary"]["received_bytes"] == 0
    assert (consumer / path.name).read_bytes() == private
    assert path.read_bytes() == private
    assert not mona_origin.body_calls and not mona_origin.metadata_calls


@pytest.mark.parametrize(
    "fixture,expected",
    [
        (
            "v1",
            {
                "SRX201000_SRR101001_1.fastq.gz": ("renamed", "public"),
                "SRX201000_SRR101001_2.fastq.gz": ("renamed", "public"),
                "SRR101002.fastq.gz": ("distribution_match", "public"),
                "SRX201001_SRR101003.fastq.gz": ("insufficient_metadata", "local"),
                "SRX201002_SRR101004.fastq.gz": ("converted", "local"),
            },
        ),
        (
            "v2",
            {
                "treated_1.fastq.gz": ("renamed", "public"),
                "treated_2.fastq.gz": ("recompressed", "local"),
                "treated_5.fastq.gz": ("undetermined", "local"),
                "ERX202003_ERR102006_1.fastq.gz": ("converted", "local"),
                "ERX202003_ERR102006_2.fastq.gz": ("converted", "local"),
                "ERX202003_ERR102006_3.fastq.gz": ("converted", "local"),
                "unknown.fastq.gz": ("insufficient_metadata", "local"),
            },
        ),
        ("v2-merge", {"ERX202002.fastq.gz": ("merged", "local")}),
    ],
)
def test_at30_cli_fetchngs_adoption_distinguishes_public_and_local_bytes(
    fixture,
    expected,
    tmp_path,
    mona_cli,
    mona_origin,
):
    fixtures = Path(__file__).parents[1] / "fixtures/sources/fetchngs"
    project = tmp_path / fixture
    shutil.copytree(fixtures / fixture, project)
    bodies = {
        path: base64.b64decode(payload)
        for path, payload in json.loads((project / "payloads.json").read_text()).items()
    }
    for path, payload in bodies.items():
        destination = project / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(payload)

    catalogue = {}
    for row in json.loads((project / "public.json").read_text()):
        catalogue.setdefault(row["run"], []).append(row)
    public_members = {
        row["member"] for entries in catalogue.values() for row in entries
    }

    def report(request):
        run = request.url.params["accession"]
        rows = catalogue.get(run, [])
        assert request.url.params["result"] == "read_run"
        if not rows:
            return httpx.Response(200, json=[])
        return httpx.Response(
            200,
            json=[
                {
                    "run_accession": run,
                    "library_layout": "PAIRED" if len(rows) == 2 else "SINGLE",
                    "fastq_ftp": ";".join(
                        f"{mona_origin.url}/reads/{row['member']}" for row in rows
                    ),
                    "fastq_md5": ";".join(row["md5"] for row in rows),
                    "fastq_bytes": ";".join(str(row["size"]) for row in rows),
                }
            ],
        )

    mona_origin.metadata_routes[_ENA_REPORT] = report
    args = ("adopt", project, "--format", "fetchngs", "--details")
    code, preview = mona_cli(*args)
    assert (code, preview["status"]) == (0, "success"), preview
    report_rows = {Path(row["path"]).name: row for row in preview["details"]["items"]}
    assert {
        name: (row["relation"], row["disposition"]) for name, row in report_rows.items()
    } == expected
    public = {
        name: row["source"]["member"]
        for name, row in report_rows.items()
        if row["disposition"] == "public"
    }
    assert set(public.values()) <= public_members
    assert not (project / "inputs.mona.json").exists()
    code, applied = mona_cli(*args, "--apply")
    assert (code, applied["status"]) == (0, "success"), applied
    assert applied["summary"]["download_bytes"] == 0 and not mona_origin.body_calls
    if public:
        assert mona_origin.metadata_calls
    fixed = read_snapshot(project / "inputs.mona.json")
    assert {
        Path(item.path).name: item.sources[0].member
        for item in fixed.inputs
        if item.sources[0].provider == "ena"
    } == public
    assert {item.path: item.content for item in fixed.inputs} == {
        path: Content.from_bytes(payload) for path, payload in bodies.items()
    }
    assert {path: (project / path).read_bytes() for path in bodies} == bodies


def test_at29_cli_reports_deletion_conflict_and_missing_base_without_merging(
    tmp_path, mona_cli
):
    original = tmp_path / "source"
    original.mkdir()
    for name in ("leave", "retain"):
        (original / name).write_bytes(name.encode())

    def run(*args):
        code, result = mona_cli(*args)
        assert (code, result["status"]) == (0, "success"), result
        return result

    run("adopt", original, "--format", "files", "--apply")
    base = original / "inputs.mona.json"
    later = tmp_path / "removed.mona.json"
    run("snapshot", "create", later, "--snapshot", base, "--input", "path:retain")
    target = tmp_path / "local"
    run("init", target)
    run("--project", target, "import", base, "--apply")
    run("--project", target, "selection", "create", "retained-locally", "path:leave")
    run("--project", target, "sync", "--offline")
    local = target / "inputs.mona.json"
    original_bytes, local_bytes = base.read_bytes(), local.read_bytes()
    input_id = next(
        item.id for item in read_snapshot(local).inputs if item.path == "leave"
    )
    conflict = run("--project", target, "import", "compare", later, "--details")
    assert conflict["summary"]["applied"] is False
    (row,) = (
        row
        for row in conflict["details"]["items"]
        if row["key"] == f"{input_id}#membership"
    )
    assert (
        row["disposition"] == "conflict"
        and row["local"]["present"]
        and not row["upstream"]["present"]
    )

    code, missing = mona_cli(
        "--project", original, "import", "compare", later, "--details"
    )
    assert (code, missing["status"], missing["summary"]["base_snapshot_id"]) == (
        3,
        "partial",
        None,
    )
    assert {row["code"] for row in missing["diagnostics"]} == {"import_base_missing"}
    assert missing["summary"]["applied"] is False
    assert base.read_bytes() == original_bytes
    assert local.read_bytes() == local_bytes


def test_at33_at34_cli_separates_cache_hits_from_public_source_restorability(
    tmp_path,
    mona_cli,
    mona_origin,
):
    project = tmp_path / "local"
    stored = b"fixed reads"
    origin = mona_origin.url
    mona_origin.payloads["/primary"] = stored

    def run(*args):
        code, result = mona_cli(*args)
        assert (code, result["status"]) == (0, "success"), result
        return result

    run("init", project)
    run("--project", project, "add", origin + "/primary")
    run("--project", project, "sync")
    definition = project / "inputs.mona.json"
    fixed = read_snapshot(definition)
    mona_origin.payloads["/primary"] = b"x" * len(stored)
    restored = tmp_path / "normal"
    execution = run("restore", definition, "--target", restored)
    assert execution["summary"]["received_bytes"] == 0
    assert (restored / "primary").read_bytes() == stored
    assert mona_origin.body_calls == {"/primary": 1}

    code, independent = mona_cli("verify-public", definition, "--details")
    assert (code, independent["status"]) == (1, "failed")
    assert independent["summary"]["publicly_restored"] is False
    assert {
        row["status"]
        for row in independent["details"]["items"]
        if row["kind"] == "source"
    } == {
        "mismatch",
    }
    assert mona_origin.body_calls == {"/primary": 2}

    mona_origin.payloads.pop("/primary")
    mona_origin.payloads["/mirror"] = stored
    (item,) = fixed.inputs
    alternates = replace(
        fixed,
        inputs=(
            replace(
                item,
                sources=(
                    *item.sources,
                    Source("url", url=origin + "/mirror"),
                ),
            ),
        ),
    )
    standalone = tmp_path / "alternate.mona.json"
    write_snapshot(standalone, alternates)
    checked = run("verify-public", standalone, "--details")
    assert checked["summary"]["publicly_restored"] is True
    outcomes = {
        row["source"]["url"]: row["status"]
        for row in checked["details"]["items"]
        if row["kind"] == "source"
    }
    assert outcomes == {
        origin + "/primary": "unavailable",
        origin + "/mirror": "verified",
    }
    assert mona_origin.body_calls["/mirror"] == 1
    assert read_snapshot(definition) == fixed


def test_at28_cli_imports_only_selected_fixed_definition_and_restores_after_origin_removal(
    tmp_path,
    mona_cli,
    mona_origin,
):
    origin, destination = (tmp_path / name for name in ("origin", "destination"))

    def run(*args):
        code, result = mona_cli(*args)
        assert (code, result["status"]) == (0, "success"), result
        return result

    for project in (origin, destination):
        run("init", project)
    for key in ("reads", "outside-scope"):
        mona_origin.payloads["/" + key] = key.encode()
        run("--project", origin, "add", mona_origin.url + "/" + key)
    run("--project", origin, "selection", "create", "pilot", "reads")
    run("--project", origin, "selection", "create", "outside", "outside-scope")
    run("--project", origin, "sync")
    source = origin / "inputs.mona.json"
    before = read_snapshot(source)
    original = next(item for item in before.inputs if item.path == "reads")
    for _ in range(2):
        run(
            "--project",
            destination,
            "import",
            source,
            "--selection",
            "pilot",
            "--apply",
        )
    imported = destination / "inputs.mona.json"
    definition = read_snapshot(imported)
    assert (
        len(definition.imports)
        == len(definition.requests)
        == len(definition.inputs)
        == 1
    )
    assert [row.name for row in definition.selections] == ["pilot"]
    assert (
        definition.inputs[0].content == original.content
        and definition.inputs[0].sources == original.sources
    )
    assert "outside-scope" not in imported.read_text()
    assert {entry.name for entry in destination.iterdir()} >= {
        "inputs.mona.json",
        "mona.toml",
    }
    assert not (destination / "reads").exists()
    assert mona_origin.body_calls == {"/reads": 1, "/outside-scope": 1}

    # Move the entire source project, including its snapshot and workspace.
    origin.rename(tmp_path / "removed")
    assert not source.exists()
    before_imported = imported.read_bytes()
    result = run("--project", destination, "sync", "--no-cache")
    assert result["summary"]["received_bytes"] == len(mona_origin.payloads["/reads"])
    assert (destination / "reads").read_bytes() == mona_origin.payloads["/reads"]
    assert not (destination / "outside-scope").exists()
    assert imported.read_bytes() == before_imported
    assert mona_origin.body_calls == {"/reads": 2, "/outside-scope": 1}
