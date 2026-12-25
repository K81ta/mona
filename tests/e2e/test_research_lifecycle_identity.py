"""CLI scenarios for lineage, publication, and reproducible analysis revisions."""

import json
from urllib.parse import urlsplit

from lifecycle_fixtures import (
    accession_source,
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


def test_wf09_at32_at43_gencode_revisions_and_historical_inputs(
    tmp_path, mona_cli, mona_origin
):
    sequencing_archive(mona_origin, 3)
    references = gencode_archive(mona_origin)
    root = tmp_path / "reference-study"
    invoke(mona_cli, "init", root)
    run = project_cli(mona_cli, root)
    add_study(run)
    add_reference(run, 46)
    run("sync")
    prior = tmp_path / "v46.mona.json"
    run("snapshot", "create", prior)
    old = read_snapshot(prior)
    assert set(read_members(old)) == {run_number(index) for index in (1, 2, 3)}
    before_edit = mona_origin.body_calls.copy()

    add_reference(run, 47, replace=True)
    status, changed = mona_cli("diff", "--project", root, "--details")
    assert status != 0
    differences = [
        row for row in changed["details"]["items"] if row["kind"] == "request_changed"
    ]
    assert {row["request_key"] for row in differences} == {"genome", "annotation"}
    assert snapshot(root) == old and mona_origin.body_calls == before_edit
    target = tmp_path / "v47-acquisition"
    fetched = run(
        "update",
        "--allow-content-change",
        "--reference-set",
        "reference",
        "--target",
        target,
    )
    assert fetched["summary"]["received_bytes"] == sum(
        map(len, references[47].values())
    )
    current = snapshot(root)
    assert current.dataset_id != old.dataset_id
    assert {item.id for item in current.inputs} == {item.id for item in old.inputs}
    assert {
        item.content.id for item in current.inputs if item.path.startswith("reference/")
    }.isdisjoint(
        item.content.id for item in old.inputs if item.path.startswith("reference/")
    )
    assert (target / "reference/genome.fa.gz").read_bytes() == references[47][
        "GRCh38.primary_assembly.genome.fa.gz"
    ]
    assert (root / "reference/genome.fa.gz").read_bytes() == references[46][
        "GRCh38.primary_assembly.genome.fa.gz"
    ]
    assert set(mona_origin.body_calls - before_edit) == {
        f"/pub/databases/gencode/Gencode_human/release_47/{member}"
        for member in references[47]
    }

    # The current analysis chooses two of the three Runs. The original Snapshot
    # still reproduces all three and its different ReferenceSet.
    recent = tmp_path / "v47.mona.json"
    scope = (
        "--run",
        run_number(1),
        "--run",
        run_number(2),
        "--reference-set",
        "reference",
    )
    run("snapshot", "create", recent, *scope)
    reduced = read_snapshot(recent)
    assert set(read_members(reduced)) == {run_number(1), run_number(2)}
    isolated = cold_storage(tmp_path / "analysis-state", mona_origin)
    for path, definition, destination in (
        (recent, reduced, tmp_path / "new-analysis"),
        (prior, old, tmp_path / "old-analysis"),
    ):
        invoke(
            mona_cli,
            "materialize",
            path,
            "--target",
            destination,
            "--exact",
            storage=isolated,
        )
        invoke(
            mona_cli,
            "verify",
            path,
            "--target",
            destination,
            "--offline",
            storage=isolated,
        )
        verify_files(destination, definition)
        assert {
            file.relative_to(destination).as_posix()
            for file in destination.rglob("*")
            if file.is_file()
        } == {item.path for item in definition.inputs}
    assert read_snapshot(prior) == old

    direct = tmp_path / "direct-v47"
    invoke(mona_cli, "init", direct)
    fresh = project_cli(mona_cli, direct)
    add_study(fresh)
    add_reference(fresh, 47)
    fresh("sync")
    direct_v47 = snapshot(direct)
    assert direct_v47.dataset_id == current.dataset_id
    assert {
        item.id for item in direct_v47.inputs if item.path.startswith("reference/")
    } != {item.id for item in current.inputs if item.path.startswith("reference/")}


def test_wf10_wf14_at43_local_and_archive_paired_reads_share_dataset_identity(
    tmp_path, mona_cli, mona_origin
):
    (row,) = sequencing_archive(mona_origin, 1, paired=True)
    accession = row["run_accession"]
    body_paths = [urlsplit(url).path for url in row["fastq_ftp"].split(";")]
    first = tmp_path / "first-researcher"
    second = tmp_path / "second-researcher"
    invoke(mona_cli, "init", first)
    invoke(mona_cli, "init", second)
    local = project_cli(mona_cli, first)
    public = project_cli(mona_cli, second)
    for index, path in enumerate(body_paths, 1):
        (first / f"sample_R{index}.fastq.gz").write_bytes(mona_origin.payloads[path])
        local("add", f"local:sample_R{index}.fastq.gz", "--key", f"sample-r{index}")
    local("binding", "set", "lab-pair", "Pair", "R1=sample-r1", "R2=sample-r2")
    local("sync", "--offline")
    original = snapshot(first)
    assert all(item.sources[0].provider == "local" for item in original.inputs)

    assignments = []
    for index, path in enumerate(body_paths, 1):
        source = accession_source(accession, path.rsplit("/", 1)[-1])
        assignments.extend(
            ("--rebind", f"sample_R{index}.fastq.gz={json.dumps(source)}")
        )
    published = tmp_path / "publication.mona.json"
    before = mona_origin.body_calls.copy()
    publication = local("publish", *assignments, "--output", published, "--apply")
    expected_bytes = sum(len(mona_origin.payloads[path]) for path in body_paths)
    assert publication["summary"]["received_bytes"] == expected_bytes
    fixed = read_snapshot(published)
    assert (
        fixed.snapshot_id != original.snapshot_id
        and fixed.dataset_id == original.dataset_id
    )
    assert fixed.bindings == original.bindings
    assert {item.id: item.content for item in fixed.inputs} == {
        item.id: item.content for item in original.inputs
    }
    assert {item.sources[0].accession for item in fixed.inputs} == {accession}
    assert set(mona_origin.body_calls - before) == set(body_paths)

    before = mona_origin.body_calls.copy()
    verified = local("verify-public", published, "--max-download-bytes", expected_bytes)
    assert verified["summary"]["publicly_restored"] is True
    assert verified["summary"]["received_bytes"] == expected_bytes
    assert set(mona_origin.body_calls - before) == set(body_paths)

    public("add", f"ena:{accession}", "--key", "sample")
    public(
        "binding",
        "set",
        "archive-pair",
        "Pair",
        *(
            f"R{index}=request:sample#{path.rsplit('/', 1)[-1]}"
            for index, path in enumerate(body_paths, 1)
        ),
    )
    public("sync")
    direct = snapshot(second)
    assert direct.dataset_id == fixed.dataset_id
    assert {item.id for item in direct.inputs}.isdisjoint(
        item.id for item in fixed.inputs
    )
    assert {item.content for item in direct.inputs} == {
        item.content for item in fixed.inputs
    }
    assert len(direct.bindings) == len(fixed.bindings) == 1
    assert [child.role for child in direct.bindings[0].children] == ["R1", "R2"]
    assert snapshot(first) == original


def test_at42_logical_input_id_survives_rename_move_rebind_and_revision(
    tmp_path, mona_cli, mona_origin
):
    root = tmp_path / "study"
    invoke(mona_cli, "init", root)
    run = project_cli(mona_cli, root)
    payload = b"original laboratory data"
    revised = b"corrected laboratory data"
    mona_origin.payloads["/start"] = payload
    mona_origin.payloads["/mirror"] = payload
    start_url, mirror_url = (mona_origin.url + path for path in ("/start", "/mirror"))
    run("add", start_url, "--key", "input", "--output", "start.bin")
    run("sync")
    (original,) = snapshot(root).inputs

    renamed = root / "renamed.bin"
    (root / original.path).rename(renamed)
    run(
        "rediscover",
        root,
        "--input",
        original.id,
        "--adopt-placement",
        "--apply",
        "--offline",
    )
    (renamed_item,) = snapshot(root).inputs
    assert renamed_item.path == "renamed.bin" and renamed_item.id == original.id
    relocated = root / "subdir" / renamed.name
    relocated.parent.mkdir()
    renamed.rename(relocated)
    run(
        "rediscover",
        relocated.parent,
        "--input",
        original.id,
        "--adopt-placement",
        "--apply",
        "--offline",
    )
    (relocated_item,) = snapshot(root).inputs
    assert (
        relocated_item.path == "subdir/renamed.bin" and relocated_item.id == original.id
    )

    run("remove", "input")
    run("add", mirror_url, "--key", "input", "--output", relocated_item.path)
    run("update", "--rebind", original.id)
    rebound = snapshot(root)
    (mirrored,) = rebound.inputs
    assert mirrored.sources[0].url == mirror_url
    assert mirrored.id == original.id and mirrored.content == original.content
    assert relocated.read_bytes() == payload
    assert mona_origin.body_calls == {"/start": 1, "/mirror": 1}

    mona_origin.payloads["/mirror"] = revised
    updated_target = tmp_path / "revision"
    run("update", "--allow-content-change", "--target", updated_target)
    revision = snapshot(root)
    (changed,) = revision.inputs
    assert changed.path == relocated_item.path and changed.id == original.id
    assert (
        changed.content == Content.from_bytes(revised)
        and rebound.dataset_id != revision.dataset_id
    )
    assert mona_origin.body_calls["/mirror"] == 2
    assert (updated_target / changed.path).read_bytes() == revised
    assert relocated.read_bytes() == payload


def test_wf12_new_agent_reads_execution_progress_and_history_from_json(
    tmp_path, mona_cli, mona_origin
):
    root = tmp_path / "study"
    invoke(mona_cli, "init", root)
    run = project_cli(mona_cli, root)
    bodies = {
        "/study": b"previous data",
        "/pilot-extra": b"new pilot bytes",
        "/later": b"still pending",
    }
    mona_origin.payloads.update(bodies)
    run("add", mona_origin.url + "/study")
    run("sync")
    previous = snapshot(root)
    prior_analysis = tmp_path / "original-analysis.mona.json"
    run("snapshot", "create", prior_analysis)
    (root / "study").unlink()
    for new in ("pilot-extra", "later"):
        run("add", f"{mona_origin.url}/{new}")
    run("resolve", state="partial")
    run("sync", "--request", "pilot-extra", state="partial")

    # The consumer uses a new sequence of CLI invocations without analysing
    # the prior command output or the local cache index directly.
    current = run("status", "--details", state="partial")
    assert current["summary"]["requests"] == 3
    assert current["summary"]["snapshot_id"] == previous.snapshot_id
    assert current["summary"]["missing_inputs"] == 2
    assert current["summary"]["pinned_inputs"] == 2
    pending = run("pending", "--details", state="partial")
    assert pending["summary"]["pending_inputs"] == 3
    assert [
        item["path"] for item in pending["details"]["items"] if not item["pinned"]
    ] == ["later"]
    intent_sources = run("list", "--table", "sources")
    assert {row["url"] for row in intent_sources["details"]["items"]} == {
        mona_origin.url + path for path in bodies
    }
    diff = run("diff")
    assert {
        row["request_key"]
        for row in diff["details"]["items"]
        if row["kind"] == "request_added"
    } == {
        "pilot-extra",
        "later",
    }
    plan = run("plan", "--details")
    assert plan["summary"]["reusable_bytes"] == len(bodies["/study"])
    assert plan["summary"]["new_download_bytes"] == len(bodies["/later"])
    code, blocked = mona_cli("plan", "--project", root, "--max-download-bytes", 0)
    assert code != 0 and blocked["summary"]["blockers"] >= 1
    assert "budget_exceeded" in {
        diagnostic["code"] for diagnostic in blocked["diagnostics"]
    }

    newer_analysis = tmp_path / "current-preview.mona.json"
    run(
        "snapshot",
        "create",
        newer_analysis,
        "--request",
        "study",
        "--request",
        "pilot-extra",
    )
    comparison = run("snapshot", "compare", prior_analysis, newer_analysis)
    additions = [
        row for row in comparison["details"]["items"] if row["field"] == "input"
    ]
    (added,) = additions
    assert (added["before"]["present"], added["after"]["value"]["path"]) == (
        False,
        "pilot-extra",
    )
    assert all(
        row["logical_input_id"] != previous.inputs[0].id
        or row["kind"] != "content_changed"
        for row in comparison["details"]["items"]
    )
    assert mona_origin.body_calls == {"/study": 1, "/pilot-extra": 1}
