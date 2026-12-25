"""The complete research lifecycle through the production CLI entry point."""

import json
import shutil

from lifecycle_fixtures import (
    READ_KEYS,
    accession_source,
    add_reference,
    add_study,
    cold_storage,
    fastq,
    gencode_archive,
    invoke,
    project_cli,
    read_members,
    run_number,
    sequencing_archive,
    snapshot,
    verify_files,
)

from mona.core.snapshot import read_snapshot


def test_at40_research_lifecycle_in_one_cli_scenario(mona_cli, mona_origin, tmp_path):
    rows = sequencing_archive(mona_origin, 100)
    references = gencode_archive(mona_origin)
    origin = tmp_path / "laptop"
    laptop_state = tmp_path / "laptop-state"
    first_storage = cold_storage(laptop_state, mona_origin)
    first = project_cli(mona_cli, origin, storage=first_storage)
    pilot_runs = tuple(run_number(index) for index in (1, 2))
    scope = tuple(arg for run in pilot_runs for arg in ("--run", run))

    # 1. Create new Intent for the study.
    invoke(mona_cli, "init", origin)
    add_study(first)
    # 2. Adopt the full research scope from the provider without acquiring data.
    resolved = first("resolve", state="unresolved")
    assert resolved["summary"]["unpinned_inputs"] == 100
    assert not mona_origin.body_calls
    # 3. Acquire only the two pilot Runs.
    trial = first("sync", *scope, state="partial")
    assert trial["summary"]["pinned_inputs"] == 2
    assert trial["summary"]["unpinned_inputs"] == 98
    assert not (origin / "inputs.mona.json").exists()
    # 4. Save a complete and independent pilot Snapshot.
    pilot = tmp_path / "pilot.mona.json"
    first("snapshot", "create", pilot, *scope)
    pilot_definition = read_snapshot(pilot)
    assert set(read_members(pilot_definition)) == set(pilot_runs)
    verify_files(origin, pilot_definition)
    assert sum(mona_origin.body_calls.values()) == 2

    # 5. Move the shared definitions to another environment without local state.
    research = tmp_path / "workstation"
    research.mkdir()
    for name in READ_KEYS:
        shutil.copy2(origin / name, research / name)
    shutil.rmtree(origin)
    shutil.rmtree(laptop_state)
    assert {path.name for path in research.iterdir()} == set(READ_KEYS)
    fresh_storage = cold_storage(tmp_path / "workstation-state", mona_origin)
    second = project_cli(mona_cli, research, storage=fresh_storage)
    sequencing_archive(mona_origin, 110)
    metadata_before = mona_origin.metadata_calls.copy()
    pending = second("pending", "--details", "--limit", 110, state="partial")
    assert mona_origin.metadata_calls == metadata_before
    assert pending["summary"]["pending_inputs"] == 100
    assert pending["summary"]["unpinned_inputs"] == 98
    expected_pending = {f"reads/{row['run_accession']}.fastq.gz" for row in rows[2:]}
    assert {
        item["path"] for item in pending["details"]["items"] if not item["pinned"]
    } == expected_pending
    # 6. Complete the original 100 Runs despite upstream growth.
    second("resume")
    full = snapshot(research)
    assert len(mona_origin.body_calls) == 100
    assert sum(mona_origin.body_calls.values()) == 102
    assert set(read_members(full)) == {row["run_accession"] for row in rows}
    assert not (research / "mona.pending.json").exists()
    assert read_snapshot(pilot) == pilot_definition
    verify_files(research, full)

    # 7. Import a subset by value into an independent project with zero download.
    child = tmp_path / "secondary-study"
    invoke(mona_cli, "init", child)
    branch = project_cli(mona_cli, child, storage=fresh_storage)
    branch("import", research / "inputs.mona.json", *scope, "--apply")
    branch_run = branch("sync", "--offline")
    assert branch_run["summary"]["received_bytes"] == 0
    assert set(read_members(snapshot(child))) == set(pilot_runs)
    verify_files(child, snapshot(child))

    # 8. Move one FASTQ outside its declared placement.
    original = read_members(full)[pilot_runs[0]]
    moved = research / "moved" / "renamed.fastq.gz"
    moved.parent.mkdir()
    (research / original.path).rename(moved)
    report = second("status", "--input", original.id, "--details")
    assert report["summary"]["missing_inputs"] == 1
    # 9. Rediscover it and adopt its measured new project-relative location.
    before = mona_origin.body_calls.copy()
    matches = second("rediscover", moved.parent, "--input", original.id, "--offline")
    assert matches["details"]["items"][0]["content_id"] == original.content.id
    second(
        "rediscover",
        moved.parent,
        "--input",
        original.id,
        "--offline",
        "--adopt-placement",
        "--apply",
    )
    rediscovered = snapshot(research)
    relocated = read_members(rediscovered)[pilot_runs[0]]
    assert (relocated.id, relocated.content) == (original.id, original.content)
    assert relocated.path == "moved/renamed.fastq.gz"
    assert rediscovered.dataset_id == full.dataset_id
    assert mona_origin.body_calls == before

    # 10. Release a placed file while preserving its Content and Dataset IDs.
    to_release = read_members(rediscovered)[pilot_runs[1]]
    second("release", to_release.id, "--dry-run")
    assert (research / to_release.path).is_file()
    second("release", to_release.id)
    assert not (research / to_release.path).exists()
    assert snapshot(research) == rediscovered
    # 11. Exclude one Sample's Run from the analysis Selection without deleting it.
    all_runs = sorted(read_members(rediscovered))
    excluded_run = run_number(3)
    second("selection", "create", "analysis", *all_runs)
    second("selection", "remove", "analysis", excluded_run)
    assert (research / read_members(rediscovered)[excluded_run].path).is_file()

    # 12. Switch the declared reference from GENCODE v46 to v47.
    add_reference(second, 46)
    second("sync", "--request", "genome", "--request", "annotation")
    old = tmp_path / "analysis-v46.mona.json"
    old_scope = ("--selection", "analysis", "--reference-set", "reference")
    second("snapshot", "create", old, *old_scope)
    old_definition = read_snapshot(old)
    add_reference(second, 47, replace=True)
    v47_target = tmp_path / "v47-reference"
    second(
        "update",
        "--allow-content-change",
        "--reference-set",
        "reference",
        "--target",
        v47_target,
    )
    assert (v47_target / "reference/genes.gtf.gz").read_bytes() == references[47][
        "gencode.v47.annotation.gtf.gz"
    ]
    assert (research / "reference/genes.gtf.gz").read_bytes() == references[46][
        "gencode.v46.annotation.gtf.gz"
    ]
    # 13. Save a new analysis Snapshot with the v47 ReferenceSet and private data.
    public_run = run_number(111)
    _, private_path, payload = fastq(mona_origin, public_run)
    (research / "private.fastq.gz").write_bytes(payload)
    second("add", "local:private.fastq.gz", "--key", "private")
    second("sync", "--offline", "--request", "private")
    revised = tmp_path / "analysis-v47.mona.json"
    second("snapshot", "create", revised, *old_scope, "--request", "private")
    latest = read_snapshot(revised)
    assert len(latest.inputs) == 102
    assert excluded_run not in read_members(latest)
    assert to_release.id in {item.id for item in latest.inputs}
    assert not (research / to_release.path).exists()

    # 14. Restore the old version and pilot in separate exact analysis trees.
    old_target = tmp_path / "old-analysis"
    second("materialize", old, "--target", old_target, "--exact", "--offline")
    verify_files(old_target, old_definition)
    assert (old_target / "reference/genes.gtf.gz").read_bytes() == references[46][
        "gencode.v46.annotation.gtf.gz"
    ]
    pilot_target = tmp_path / "pilot-analysis"
    second("restore", pilot, "--target", pilot_target, "--offline")
    verify_files(pilot_target, pilot_definition)
    assert read_snapshot(old) == old_definition

    # 15. Rebind the local FASTQ to its newly published ENA accession.
    sequencing_archive(mona_origin, 111)
    publication = tmp_path / "published.mona.json"
    local = next(item for item in latest.inputs if item.path == "private.fastq.gz")
    new_source = json.dumps(accession_source(public_run), separators=(",", ":"))
    second(
        "publish",
        revised,
        "--rebind",
        f"{local.id}={new_source}",
        "--output",
        publication,
        "--apply",
    )
    public = read_snapshot(publication)
    published = next(item for item in public.inputs if item.id == local.id)
    assert (published.content, published.sources[0].accession) == (
        local.content,
        public_run,
    )
    assert (
        public.dataset_id == latest.dataset_id
        and public.snapshot_id != latest.snapshot_id
    )

    # 16. Verify from the public origin even though all original bytes exist locally.
    before = mona_origin.body_calls.copy()
    independently_verified = second("verify-public", publication)
    assert independently_verified["summary"]["publicly_restored"] is True
    assert sum((mona_origin.body_calls - before).values()) == len(public.inputs)
    assert mona_origin.body_calls[private_path] == before[private_path] + 1

    # 17. Copy only the public Snapshot to a third party with an empty cache.
    recipient = tmp_path / "recipient"
    recipient.mkdir()
    shared = recipient / publication.name
    shutil.copy2(publication, shared)
    target = recipient / "data"
    clean = cold_storage(recipient / "fresh-state", mona_origin)
    assert set(recipient.iterdir()) == {shared}
    before = mona_origin.body_calls.copy()
    invoke(mona_cli, "restore", shared, "--target", target, storage=clean)
    assert sum((mona_origin.body_calls - before).values()) == len(public.inputs)
    invoke(mona_cli, "verify", shared, "--target", target, "--offline", storage=clean)
    assert not (target / "mona.toml").exists()
    verify_files(target, public)
