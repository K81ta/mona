"""Run archive, transfer and cross-environment research workflows through the CLI."""

import csv
import json
import shutil
from gzip import compress
from hashlib import shake_256
from urllib.parse import urlsplit

from lifecycle_fixtures import (
    add_reference,
    add_study,
    cold_storage,
    gencode_archive,
    invoke,
    project_cli,
    read_members,
    run_number,
    sequencing_archive,
    snapshot,
    verify_files,
)

from mona.core.models import Content
from mona.core.snapshot import read_snapshot


def test_wf01_wf04_wf11_at02_public_acquisition_reuse_and_independent_reproduction(
    tmp_path,
    mona_cli,
    mona_origin,
    monkeypatch,
):
    rows = sequencing_archive(mona_origin, 100)
    references = gencode_archive(mona_origin)
    source = tmp_path / "source-study"
    invoke(mona_cli, "init", source)
    first = project_cli(mona_cli, source)
    add_study(first)
    add_reference(first, 46)
    expected_bytes = sum(int(row["fastq_bytes"]) for row in rows) + sum(
        map(len, references[46].values())
    )
    preview = first("plan")
    assert preview["summary"]["logical_inputs"] == 102
    assert preview["summary"]["new_download_contents"] == 102
    reads_only = first("plan", "--request", "reads")
    assert reads_only["summary"]["new_download_bytes"] == sum(
        int(row["fastq_bytes"]) for row in rows
    )
    assert not mona_origin.body_calls
    acquired = first("sync")
    assert acquired["summary"]["received_bytes"] == expected_bytes
    original = snapshot(source)
    assert acquired["summary"]["completeness"]["snapshot"] == "complete"
    assert len(original.inputs) == 102
    listing = tmp_path / "analysis-tables"
    first("list", "--output", listing)
    with (listing / "sources.tsv").open(newline="") as file:
        sources = list(csv.DictReader(file, delimiter="\t"))
    assert {row["accession"] for row in sources if row["provider"] == "ena"} == {
        row["run_accession"] for row in rows
    }
    with (listing / "binding_edges.tsv").open(newline="") as file:
        assert {row["role"] for row in csv.DictReader(file, delimiter="\t")} == {
            "genome",
            "annotation",
        }
    before_metadata = mona_origin.metadata_calls.copy()
    first("verify", "--offline")
    assert mona_origin.metadata_calls == before_metadata

    # B imports exactly 20 of A's 100 Runs and the complete reference set.
    run_ids = {row["run_accession"] for row in rows[:20]}
    scope = tuple(arg for accession in sorted(run_ids) for arg in ("--run", accession))
    project_b = tmp_path / "dependent-study"
    invoke(mona_cli, "init", project_b)
    second = project_cli(mona_cli, project_b)
    before = mona_origin.body_calls.copy()
    second(
        "import",
        source / "inputs.mona.json",
        *scope,
        "--reference-set",
        "reference",
        "--apply",
    )
    reuse = second("plan", "--offline")
    assert reuse["summary"]["new_download_bytes"] == 0
    reused = second("sync", "--offline")
    assert reused["summary"]["received_bytes"] == 0
    imported = snapshot(project_b)
    assert len(imported.inputs) == 22 and set(read_members(imported)) == run_ids
    assert [binding.kind for binding in imported.bindings] == ["ReferenceSet"]
    assert mona_origin.body_calls == before

    # A third party starts with a single file in a separate empty environment.
    recipient = tmp_path / "recipient"
    recipient.mkdir()
    shared = recipient / "paper.mona.json"
    shutil.copy2(source / "inputs.mona.json", shared)
    shutil.rmtree(source)
    second("verify", "--offline")
    assert snapshot(project_b) == imported
    verify_files(project_b, imported)

    monkeypatch.chdir(recipient)
    third = cold_storage(tmp_path / "anonymous-state", mona_origin)
    assert set(recipient.iterdir()) == {shared}
    overview = invoke(mona_cli, "list", shared, "--table", "definition", storage=third)
    assert overview["details"]["items"][0]["dataset_id"] == original.dataset_id
    proposed = invoke(
        mona_cli, "plan", shared, "--target", recipient / "data", storage=third
    )
    assert proposed["summary"]["new_download_bytes"] == expected_bytes
    assert mona_origin.body_calls == before
    restored = invoke(
        mona_cli, "restore", shared, "--target", recipient / "data", storage=third
    )
    assert restored["summary"]["received_bytes"] == expected_bytes
    assert sum((mona_origin.body_calls - before).values()) == len(original.inputs)
    invoke(
        mona_cli,
        "verify",
        shared,
        "--target",
        recipient / "data",
        "--offline",
        storage=third,
    )
    verify_files(recipient / "data", original)
    assert not (recipient / "data/mona.toml").exists()

    downstream = tmp_path / "third-party-study"
    invoke(mona_cli, "init", downstream, storage=third)
    downstream_cli = project_cli(mona_cli, downstream, storage=third)
    downstream_cli("import", shared, "--run", run_number(1), "--apply", "--offline")
    restored_part = downstream_cli("sync", "--offline")
    assert restored_part["summary"]["received_bytes"] == 0
    assert set(read_members(snapshot(downstream))) == {run_number(1)}


def test_wf03_at05_at24_at48_staging_lifecycle_and_explicit_adoption(
    tmp_path, mona_cli, mona_origin
):
    original = sequencing_archive(mona_origin, 100)
    root = tmp_path / "study"
    invoke(mona_cli, "init", root)
    run = project_cli(mona_cli, root)
    add_study(run)
    run("resolve", state="unresolved")
    held = root / "mona.pending.json"
    assert held.is_file() and not (root / "inputs.mona.json").exists()

    refused, invalid = mona_cli("restore", held, "--target", tmp_path / "invalid")
    assert refused != 0 and invalid["diagnostics"][0]["code"] == "invalid_snapshot"
    saved = held.read_bytes()
    held.unlink()
    code, missing = mona_cli("resume", "--project", root)
    assert code != 0 and missing["diagnostics"][0]["code"] == "pending_missing"
    modified = json.loads(saved)
    modified["inputs"][0]["path"] = "reads/unapproved.fastq.gz"
    held.write_text(json.dumps(modified))
    code, conflict = mona_cli("resume", "--project", root)
    assert code != 0 and conflict["diagnostics"][0]["code"] == "pending_conflict"
    assert not mona_origin.body_calls
    assert not (root / "inputs.mona.json").exists()
    held.write_bytes(saved)

    pilot_runs = {run_number(1), run_number(2)}
    scope = tuple(
        arg for accession in sorted(pilot_runs) for arg in ("--run", accession)
    )
    trial = run("sync", *scope, state="partial")
    assert trial["summary"]["completeness"]["snapshot"] == "incomplete"
    pilot = tmp_path / "pilot.mona.json"
    run("snapshot", "create", pilot, *scope)
    pilot_definition = read_snapshot(pilot)
    assert set(read_members(pilot_definition)) == pilot_runs
    pilot_body_calls = mona_origin.body_calls.copy()
    assert sum(pilot_body_calls.values()) == 2
    run("resume")
    assert all(mona_origin.body_calls[path] == 1 for path in pilot_body_calls)
    assert len(mona_origin.body_calls) == 100
    current = snapshot(root)
    assert set(read_members(current)) == {row["run_accession"] for row in original}
    assert read_snapshot(pilot) == pilot_definition
    assert {path.name for path in root.iterdir() if path.is_file()} == {
        "mona.toml",
        "inputs.mona.json",
    }
    code, completed = mona_cli("resume", "--project", root)
    assert code != 0 and completed["diagnostics"][0]["code"] == "pending_missing"

    all_rows = sequencing_archive(mona_origin, 110)
    expected_new = {urlsplit(row["fastq_ftp"]).path for row in all_rows[100:]}
    before = mona_origin.body_calls.copy()
    retired = tmp_path / "original-analysis"
    run("restore", root / "inputs.mona.json", "--target", retired)
    verify_files(retired, current)
    assert len(list((retired / "reads").iterdir())) == 100
    assert mona_origin.body_calls == before
    upstream = run("upstream", "--details", "--limit", 500)
    changes = [
        row
        for row in upstream["details"]["items"]
        if row.get("field") == "upstream.member_added"
    ]
    assert len(changes) == 10
    assert snapshot(root) == current and not held.exists()
    assert mona_origin.body_calls == before
    run("sync")
    assert snapshot(root) == current and mona_origin.body_calls == before
    run("update", "--allow-content-change")
    assert set(read_members(snapshot(root))) == {
        row["run_accession"] for row in all_rows
    }
    assert set(mona_origin.body_calls - before) == expected_new
    assert len(list((retired / "reads").iterdir())) == 100


def test_wf06_relocated_fastq_is_rediscovered_without_transfer(
    tmp_path, mona_cli, mona_origin
):
    payload = compress(b"@read\nACGT\n+\nIIII\n", mtime=0)
    root = tmp_path / "study"
    invoke(mona_cli, "init", root)
    run = project_cli(mona_cli, root)
    mona_origin.payloads["/large.fastq.gz"] = payload
    run(
        "add",
        mona_origin.url + "/large.fastq.gz",
        "--key",
        "reads",
        "--output",
        "reads/large.fastq.gz",
    )
    run("sync")
    initial = snapshot(root)
    (item,) = initial.inputs
    original = root / item.path
    intermediate = original.with_name("actual.fastq.gz")
    original.rename(intermediate)
    missing = run("status", "--input", item.id, "--details")
    assert missing["summary"]["missing_inputs"] == 1
    candidates = run("rediscover", intermediate.parent, "--input", item.id, "--offline")
    assert candidates["details"]["items"] == [
        {
            "content_id": item.content.id,
            "logical_input_id": item.id,
            "path": str(intermediate),
        }
    ]
    run("rediscover", intermediate.parent, "--input", item.id, "--apply", "--offline")
    run("sync", "--offline", "--no-cache")
    assert original.read_bytes() == intermediate.read_bytes() == payload
    assert snapshot(root) == initial
    intermediate.unlink()

    renamed = root / "archived" / "distinct.fastq.gz"
    renamed.parent.mkdir()
    original.rename(renamed)
    run(
        "rediscover",
        renamed.parent,
        "--input",
        item.id,
        "--apply",
        "--adopt-placement",
        "--offline",
    )
    layout = snapshot(root)
    (placed,) = layout.inputs
    assert (placed.id, placed.content) == (item.id, item.content)
    assert placed.path == "archived/distinct.fastq.gz"
    assert (
        layout.dataset_id == initial.dataset_id
        and layout.snapshot_id != initial.snapshot_id
    )
    assert mona_origin.body_calls == {"/large.fastq.gz": 1}


def test_wf07_released_fastq_remains_restorable(tmp_path, mona_cli, mona_origin):
    sequence = b"ACGT" * (1024 * 512)
    raw_quality = shake_256(b"deterministic quality fixture").digest(len(sequence))
    quality = raw_quality.translate(bytes(33 + value % 42 for value in range(256)))
    payload = compress(b"@read\n" + sequence + b"\n+\n" + quality + b"\n", mtime=0)
    assert len(payload) > 1024 * 1024
    root = tmp_path / "study"
    invoke(mona_cli, "init", root)
    run = project_cli(mona_cli, root)
    mona_origin.payloads["/large.fastq.gz"] = payload
    run(
        "add",
        mona_origin.url + "/large.fastq.gz",
        "--key",
        "reads",
        "--output",
        "reads/large.fastq.gz",
    )
    run("sync")
    fixed = snapshot(root)
    (placed,) = fixed.inputs
    original = root / placed.path
    run("release", placed.id, "--dry-run")
    assert original.stat().st_size == len(payload)
    run("release", placed.id)
    assert not original.exists() and fixed == snapshot(root)

    mona_origin.payloads["/unrelated"] = b"another input"
    run("add", mona_origin.url + "/unrelated", "--key", "unrelated")
    run("sync")
    assert not original.exists()
    assert placed in snapshot(root).inputs
    assert mona_origin.body_calls == {"/large.fastq.gz": 1, "/unrelated": 1}
    run(
        "restore",
        root / "inputs.mona.json",
        "--target",
        root,
        "--input",
        placed.id,
        "--no-cache",
    )
    assert original.read_bytes() == payload
    assert mona_origin.body_calls["/large.fastq.gz"] == 2


def test_at49_unpinned_mutable_url_is_independent_of_a_warm_cache(
    tmp_path, mona_cli, mona_origin
):
    path = "/mutable"
    original = b"previous version"
    revised = b"revision version"
    assert len(original) == len(revised)
    mona_origin.payloads[path] = original
    previous = tmp_path / "previous"
    invoke(mona_cli, "init", previous)
    old = project_cli(mona_cli, previous)
    url = mona_origin.url + path
    old("add", url)
    old("sync")
    recorded = snapshot(previous)
    assert recorded.inputs[0].content == Content.from_bytes(original)
    assert (
        mona_cli.cache.object_path(recorded.inputs[0].content).read_bytes() == original
    )

    mona_origin.payloads[path] = revised
    cold = cold_storage(tmp_path / "clean-cache", mona_origin)
    assert not cold.cache.root.exists()
    results = []
    for directory, storage in (("warm", None), ("cold", cold)):
        project = tmp_path / directory
        invoke(mona_cli, "init", project, storage=storage)
        run = project_cli(mona_cli, project, storage=storage)
        run("add", url)
        acquisition = run("sync")
        assert acquisition["summary"]["received_bytes"] == len(revised)
        results.append(snapshot(project))
        assert (project / "mutable").read_bytes() == revised
    assert results[0] == results[1] and results[0].dataset_id != recorded.dataset_id
    assert mona_origin.body_calls[path] == 3
    old("sync")
    old("verify", "--offline")
    assert (previous / "mutable").read_bytes() == original
    assert mona_origin.body_calls[path] == 3
    target = tmp_path / "failed-restore"
    code, failed = mona_cli(
        "restore",
        previous / "inputs.mona.json",
        "--target",
        target,
        "--no-cache",
        storage=cold,
    )
    assert code != 0 and "content_mismatch" in {
        item["code"] for item in failed["diagnostics"]
    }
    assert snapshot(previous) == recorded and not (target / "mutable").exists()
    assert mona_origin.body_calls[path] == 4
