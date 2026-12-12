"""Verify analysis scopes, non-destructive Intent edits and archive read relationships."""

import json
from gzip import compress
from hashlib import md5
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from lifecycle_fixtures import invoke, project_cli, snapshot, verify_files
from workflow_fixtures import capture_inputs, data_paths

from mona.core.intent import read_intent
from mona.core.models import Content


def _download_inputs(mona_cli, archive, root):
    invoke(mona_cli, "init", root)
    run = project_cli(mona_cli, root)
    for key in "abc":
        payload = f"research input {key}".encode()
        archive.payloads[f"/{key}"] = payload
        run(
            "add",
            f"{archive.url}/{key}",
            "--sha256",
            Content.from_bytes(payload).sha256,
        )
    run("sync")
    return run, snapshot(root)


def test_at25_at31_at45_selections_and_bindings_preserve_exact_analysis_inputs(
    tmp_path, mona_cli, mona_origin
):
    root = tmp_path / "study"
    run, original = _download_inputs(mona_cli, mona_origin, root)
    a, b, c = (
        next(item for item in original.inputs if item.path == name) for name in "abc"
    )
    before = mona_origin.body_calls.copy()
    run("selection", "create", "analysis", "a", "b", "c")
    run("selection", "create", "review", "b")
    run("sync", "--offline")
    selected = snapshot(root)
    assert selected.snapshot_id != original.snapshot_id
    assert selected.dataset_id == original.dataset_id
    assert {item.name: set(item.members) for item in selected.selections} == {
        "analysis": {a.id, b.id, c.id},
        "review": {b.id},
    }
    totals = run("plan", "--offline")["summary"]
    assert (totals["logical_inputs"], totals["unique_contents"]) == (3, 3)
    assert (
        totals["total_logical_bytes"]
        == totals["total_unique_bytes"]
        == sum(item.content.size for item in (a, b, c))
    )

    run("selection", "rename", "analysis", "used")
    run("sync", "--offline")
    renamed = snapshot(root)
    assert (
        renamed.dataset_id == original.dataset_id
        and renamed.snapshot_id != selected.snapshot_id
    )
    run("selection", "remove", "used", "b")
    run("sync", "--offline")
    excluded = snapshot(root)
    assert excluded.dataset_id == original.dataset_id
    assert {item.name: set(item.members) for item in excluded.selections} == {
        "used": {a.id, c.id},
        "review": {b.id},
    }
    assert (root / b.path).read_bytes() == mona_cli.cache.object_path(
        b.content
    ).read_bytes()

    path = tmp_path / "exact.mona.json"
    fixed, tables, target = capture_inputs(run, path, "--selection", "used")
    assert {item.id for item in fixed.inputs} == {a.id, c.id}
    assert {row["project_relative_path"] for row in tables["inputs"]} == {"a", "c"}
    assert {row["name"] for row in tables["selection_membership"]} == {"used"}
    assert data_paths(target) == {"a", "c"}
    snapshot_target = tmp_path / "materialized"
    invoke(
        mona_cli,
        "materialize",
        root / "inputs.mona.json",
        "--target",
        snapshot_target,
        "--exact",
        "--selection",
        "used",
        "--offline",
    )
    assert {
        file for file in data_paths(snapshot_target) if not file.startswith(".mona/")
    } == {"a", "c"}
    verify_files(snapshot_target, fixed)
    assert all((root / item.path).is_file() for item in (a, b, c))

    run("binding", "set", "analysis-order", "OrderedGroup", "member=a", "member=c")
    run("sync", "--offline")
    bound = snapshot(root)
    assert bound.inputs == original.inputs and bound.dataset_id != original.dataset_id
    run("binding", "set", "analysis-order", "OrderedGroup", "member=c", "member=a")
    run("sync", "--offline")
    reordered = snapshot(root)
    assert (
        reordered.inputs == original.inputs and reordered.dataset_id != bound.dataset_id
    )
    run(
        "add",
        f"{mona_origin.url}/a",
        "--key",
        "second-use",
        "--output",
        "second-a",
        "--sha256",
        a.content.sha256,
    )
    run("sync", "--no-download")
    repeated = snapshot(root)
    twins = {item.path: item for item in repeated.inputs if item.content == a.content}
    assert set(twins) == {"a", "second-a"} and twins["a"].id != twins["second-a"].id
    assert repeated.dataset_id != reordered.dataset_id
    totals = run("plan", "--offline")["summary"]
    assert (totals["logical_inputs"], totals["unique_contents"]) == (4, 3)
    assert (
        totals["total_logical_bytes"] - totals["total_unique_bytes"] == a.content.size
    )
    verify_files(root, repeated)
    assert mona_origin.body_calls == before


def test_at27_remove_multiple_requests_is_atomic_and_keeps_comments_content_and_snapshot(
    tmp_path, mona_cli, mona_origin
):
    root = tmp_path / "study"
    run, original = _download_inputs(mona_cli, mona_origin, root)
    intent = root / "mona.toml"
    original_file = root / "inputs.mona.json"
    spare = tmp_path / "saved.mona.json"
    run("snapshot", "create", spare)
    snapshot_bytes = original_file.read_bytes()
    saved_bytes = spare.read_bytes()
    before = mona_origin.body_calls.copy()
    declaration = intent.read_text()
    commented = "# Study documentation\n" + declaration.replace(
        'key = "c"',
        '# Notes on the retained sample\nkey = "c" # Retain this request',
    )
    assert commented != declaration
    intent.write_text(commented)
    assert {item.key for item in read_intent(intent).requests} == {"a", "b", "c"}

    code, failed = mona_cli("remove", "a", "unknown", "b", "--project", root)
    assert code != 0 and failed["diagnostics"][0]["code"] == "target_not_found"
    assert intent.read_text() == commented
    assert original_file.read_bytes() == snapshot_bytes
    proposed = run("remove", "a", "b", "--dry-run")
    assert {row["request_key"] for row in proposed["details"]["items"]} == {"a", "b"}
    assert intent.read_text() == commented
    run("remove", "a", "b")
    assert {item.key for item in read_intent(intent).requests} == {"c"}
    for comment in (
        "# Study documentation",
        "# Notes on the retained sample",
        "# Retain this request",
    ):
        assert comment in intent.read_text()
    assert original_file.read_bytes() == snapshot_bytes
    verify_files(root, original)
    run("sync", "--offline")
    assert len(snapshot(root).inputs) == 1 and snapshot(root).inputs[0].path == "c"
    assert spare.read_bytes() == saved_bytes
    for item in original.inputs:
        assert (root / item.path).read_bytes() == mona_cli.cache.object_path(
            item.content
        ).read_bytes()
    assert mona_origin.body_calls == before


def _mixed_archive(archive):
    source = (
        Path(__file__).parents[1]
        / "fixtures"
        / "sources"
        / "reads"
        / "ena_run_report.json"
    )
    rows = json.loads(source.read_text())
    archive.body_hosts.add("ftp.sra.ebi.ac.uk")
    for row in rows:
        for distribution in ("fastq", "submitted"):
            locations = row.get(f"{distribution}_ftp")
            if not locations:
                continue
            lengths = []
            checksums = []
            for location in locations.split(";"):
                path = urlsplit("https://" + location).path
                label = path.encode()
                body = compress(b"@" + label + b"\nACTG\n+\nIIII\n", mtime=0)
                archive.payloads[path] = body
                checksums.append(md5(body, usedforsecurity=False).hexdigest())
                lengths.append(str(len(body)))
            row[f"{distribution}_bytes"] = ";".join(lengths)
            row[f"{distribution}_md5"] = ";".join(checksums)

    def report(request):
        query = request.url.params
        fields = query["fields"].split(",")
        return httpx.Response(
            200,
            json=[
                {key: value for key, value in row.items() if key in fields}
                for row in rows
                if query["accession"] in (row["run_accession"], row["study_accession"])
            ],
        )

    archive.metadata_routes["GET", "www.ebi.ac.uk", "/ena/portal/api/filereport"] = (
        report
    )


def test_at26_mixed_read_layouts_and_partial_study_are_exposed_without_guessing(
    tmp_path, mona_cli, mona_origin
):
    _mixed_archive(mona_origin)
    root = tmp_path / "reads"
    invoke(mona_cli, "init", root)
    run = project_cli(mona_cli, root)
    search = run("search", "ena:PRJNA900", "--details", state="partial")
    assert {row["accession"] for row in search["details"]["items"]} == {
        "SRR901",
        "SRR902",
        "SRR903",
        "SRR904",
        "SRR906",
    }
    assert any("SRR905" in row["message"] for row in search["diagnostics"])
    assert not mona_origin.body_calls

    run("add", "ena:PRJNA900", "--key", "reads", "--placement", "generated")
    code, incomplete = mona_cli("sync", "--project", root)
    assert code != 0
    assert "resolution_incomplete" in {row["code"] for row in incomplete["diagnostics"]}
    assert not (root / "inputs.mona.json").exists()
    assert not (root / "mona.pending.json").exists()
    assert not mona_origin.body_calls
    run("remove", "reads")

    run(
        "add",
        "ena:PRJNA900",
        "--key",
        "reads",
        "--placement",
        "generated",
        "--run",
        "SRR901",
        "--run",
        "SRR902",
        "--run",
        "SRR903",
        "--run",
        "SRR904",
        "--run",
        "SRR906",
    )
    run(
        "add",
        "ena:SRR901",
        "--key",
        "originals",
        "--distribution",
        "submitted",
        "--placement",
        "submitted",
    )
    run("sync")
    discovered = snapshot(root)
    assert len(discovered.inputs) == 15
    assert discovered.bindings == ()
    assert all(item.role == "file" for item in discovered.inputs)
    items = {
        (source.accession, source.distribution, source.member): item
        for item in discovered.inputs
        for source in item.sources
    }
    generated = "ena_fastq"
    for accession, roles in (
        ("SRR901", ["R1", "R2", "unpaired"]),
        ("SRR902", ["single"]),
        ("SRR903", ["R1", "R2", "technical", "technical"]),
        ("SRR904", ["unknown"]),
        ("SRR906", ["read", "read", "read"]),
    ):
        assert sorted(
            item.sources[0].metadata["read_role"]
            for (run_id, distribution, _), item in items.items()
            if run_id == accession and distribution == generated
        ) == sorted(roles)
    for distribution in (generated, "submitted"):
        assert ("SRR901", distribution, "SRR901_1.fastq.gz") in items
    assert (
        items["SRR901", generated, "SRR901_1.fastq.gz"].content
        != items["SRR901", "submitted", "SRR901_1.fastq.gz"].content
    )
    opaque = items["SRR901", "submitted", "lane/opaque-name.fastq.gz"]
    assert opaque.sources[0].member == "lane/opaque-name.fastq.gz"
    assert "pair_key" not in opaque.sources[0].metadata
    fallback = items["SRR904", generated, "unspecified.fastq.gz"]
    assert fallback.sources[0].metadata["library_layout"] == "paired_end"
    assert "pair_key" not in fallback.sources[0].metadata

    first = items["SRR901", generated, "SRR901_1.fastq.gz"]
    mate = items["SRR901", generated, "SRR901_2.fastq.gz"]
    solo = items["SRR901", generated, "SRR901.fastq.gz"]
    second = items["SRR902", generated, "SRR902_1.fastq.gz"]
    assert first.sources[0].metadata["pair_key"] == mate.sources[0].metadata["pair_key"]
    assert (
        first.sources[0].metadata["pair_basis"]
        == mate.sources[0].metadata["pair_basis"]
        == "archive"
    )
    inferred = items["SRR901", "submitted", "SRR901_1.fastq.gz"]
    assert inferred.sources[0].metadata["read_role_basis"] == "filename"
    assert (
        first.sources[0].metadata["archive_sample"]
        == second.sources[0].metadata["archive_sample"]
    )
    run("binding", "set", "pair", "Pair", f"R1={first.path}", f"R2={mate.path}")
    run("binding", "set", "unpaired", "Unpaired", f"read={solo.path}")
    run("binding", "set", "single", "Unpaired", f"read={second.path}")
    run("binding", "set", "run1", "Run", "pair=pair", "unpaired=unpaired")
    run("binding", "set", "run2", "Run", "unpaired=single")
    run(
        "binding",
        "set",
        "sample",
        "Sample",
        "run=run1",
        "run=run2",
        "--sample-key",
        "local-sample",
    )
    run("sync", "--offline")
    output = tmp_path / "normalized"
    run("list", "--strict", "--output", output)
    tables = json.loads((output / "normalized.json").read_text())["tables"]
    by_id = {row["logical_input_id"]: row for row in tables["inputs"]}
    assert by_id[first.id]["paired_input_id"] == mate.id
    assert by_id[mate.id]["paired_input_id"] == first.id
    assert {
        row["logical_input_id"]
        for row in by_id.values()
        if row["logical_sample_key"] == "local-sample"
    } == {
        first.id,
        mate.id,
        solo.id,
        second.id,
    }
    assert (
        by_id[fallback.id]["read_role"] is None
        and by_id[fallback.id]["read_role_state"] == "unknown"
    )
    observed = {
        (row["logical_input_id"], row["field"]): row["value"]
        for row in tables["source_metadata"]
    }
    assert observed[first.id, "read_role"] == by_id[first.id]["read_role"] == "R1"
    assert observed[fallback.id, "read_role"] == observed[fallback.id, "read_role_basis"] == "unknown"
    assert (
        by_id[fallback.id]["paired_input_id"] is None
        and by_id[opaque.id]["paired_input_id"] is None
    )
    assert (
        all(count == 1 for count in mona_origin.body_calls.values())
        and len(mona_origin.body_calls) == 15
    )
    verify_files(root, snapshot(root))
