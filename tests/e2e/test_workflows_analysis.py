"""Exercise changing research cohorts, pinned analysis stages and lab imports."""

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
from workflow_fixtures import capture_inputs, data_paths

from mona.core.snapshot import read_snapshot


def test_wf08_cohort_edit_adds_20_removes_3_and_changes_one_sample_run_binding(
    tmp_path, mona_cli, mona_origin
):
    root = tmp_path / "cohort"
    invoke(mona_cli, "init", root)
    run = project_cli(mona_cli, root)
    rows = sequencing_archive(mona_origin, 121)
    sample_accessions = {row["run_accession"]: row["sample_accession"] for row in rows}
    first = run_number(1)
    second = run_number(121)
    sample_accessions[second] = sample_accessions[first]
    rows[-1]["sample_accession"] = rows[0]["sample_accession"]
    rows[-1]["secondary_sample_accession"] = rows[0]["secondary_sample_accession"]
    run(
        "add",
        *(f"ena:{run_number(index)}" for index in range(1, 101)),
        "--placement",
        "reads",
    )
    run("binding", "set", "original-run", "Run", f"file={first}")
    run(
        "binding",
        "set",
        "combined-sample",
        "Sample",
        "run=original-run",
        "--sample-key",
        sample_accessions[first],
    )
    run("sync")
    initial = tmp_path / "before.mona.json"
    before, _, before_data = capture_inputs(run, initial)
    assert len(before.inputs) == 100
    assert (
        len({sample_accessions[accession] for accession in read_members(before)}) == 100
    )
    prior_bytes = initial.read_bytes()
    prior_calls = mona_origin.body_calls.copy()

    removed = {run_number(index) for index in (2, 3, 4)}
    run("remove", *sorted(removed))
    run(
        "add",
        *(f"ena:{run_number(index)}" for index in range(101, 122)),
        "--placement",
        "reads",
    )
    run("binding", "set", "second-run", "Run", f"file={second}")
    run(
        "binding",
        "set",
        "combined-sample",
        "Sample",
        "run=original-run",
        "run=second-run",
        "--sample-key",
        sample_accessions[first],
    )
    run("sync")
    revised = tmp_path / "after.mona.json"
    after, tables, target = capture_inputs(run, revised)
    expected = {run_number(index) for index in range(1, 122)} - removed
    assert set(read_members(after)) == expected
    assert (
        len(after.inputs) == 118
        and len({sample_accessions[accession] for accession in expected}) == 117
    )
    by_run = read_members(after)
    combined = next(item for item in after.bindings if item.id == "combined-sample")
    assert {(child.role, child.ref) for child in combined.children} == {
        ("run", "original-run"),
        ("run", "second-run"),
    }
    combined_ids = {by_run[accession].id for accession in (first, second)}
    assert {
        row["logical_input_id"]
        for row in tables["inputs"]
        if row["logical_sample_id"] == combined.id
    } == combined_ids
    assert {
        row["accession"] for row in tables["sources"] if row["provider"] == "ena"
    } == expected
    assert after.dataset_id != before.dataset_id
    assert initial.read_bytes() == prior_bytes
    assert read_snapshot(initial) == before
    verify_files(before_data, before)
    for accession in removed:
        former = read_members(before)[accession]
        assert (root / former.path).is_file() and not (target / former.path).exists()
        assert (
            mona_cli.cache.object_path(former.content).read_bytes()
            == (root / former.path).read_bytes()
        )
    assert sum((mona_origin.body_calls - prior_calls).values()) == 21
    assert all(count == 1 for count in mona_origin.body_calls.values())


def test_wf13_at32_pilot_main_sensitivity_and_revision_restore_independently(
    tmp_path, mona_cli, mona_origin
):
    root = tmp_path / "longitudinal-study"
    invoke(mona_cli, "init", root)
    run = project_cli(mona_cli, root)
    references = gencode_archive(mona_origin)

    def acquire(count, *, refresh=False):
        sequencing_archive(mona_origin, count)
        if refresh:
            run(
                "update",
                "--allow-content-change",
                "--target",
                tmp_path / f"updated-workspace-{count}",
            )
        else:
            run("sync")

    def freeze(name, release, expected_runs, *scope):
        path = tmp_path / "analyses" / f"{name}.mona.json"
        fixed, tables, _ = capture_inputs(run, path, *scope)
        assert set(read_members(fixed)) == expected_runs
        assert len(fixed.inputs) == len(expected_runs) + 2
        assert {row["role"] for row in tables["binding_edges"]} == {
            "genome",
            "annotation",
        }
        members = {
            source.member: (item, source.metadata["release"])
            for item in fixed.inputs
            for source in item.sources
            if source.provider == "gencode"
        }
        assert set(members) == set(references[release])
        for member, (item, recorded_release) in members.items():
            assert recorded_release == str(release)
            assert (
                path.with_name(f"{name}.data") / item.path
            ).read_bytes() == references[release][member]
        return path, fixed, path.read_bytes()

    def ids(count):
        return {run_number(index) for index in range(1, count + 1)}

    add_study(run)
    add_reference(run, 46)
    acquire(2)
    pilot = freeze("pilot", 46, ids(2))
    assert sum(mona_origin.body_calls.values()) == 4
    acquire(100, refresh=True)
    main = freeze("main", 46, ids(100))
    assert sum(mona_origin.body_calls.values()) == 102
    excluded = {run_number(index) for index in (1, 50, 100)}
    run("selection", "create", "sensitivity", *sorted(ids(100) - excluded))
    run("sync", "--offline")
    sensitive = freeze(
        "sensitivity",
        46,
        ids(100) - excluded,
        "--selection",
        "sensitivity",
        "--reference-set",
        "reference",
    )
    assert sum(mona_origin.body_calls.values()) == 102
    add_reference(run, 47, replace=True)
    acquire(120, refresh=True)
    revised = freeze("revision", 47, ids(120))
    assert sum(mona_origin.body_calls.values()) == 124
    assert all(count == 1 for count in mona_origin.body_calls.values())
    assert (
        len({fixed.dataset_id for _, fixed, _ in (pilot, main, sensitive, revised)})
        == 4
    )

    # A separate environment starts with only a definition and fetches just
    # those immutable bytes. It does not use the original workspace or cache.
    for path, fixed, before in (pilot, main, sensitive, revised):
        restored = tmp_path / "reproduced" / path.name.removesuffix(".mona.json")
        storage = cold_storage(restored.with_suffix(".state"), mona_origin)
        before_calls = mona_origin.body_calls.copy()
        result = invoke(
            mona_cli, "restore", path, "--target", restored, storage=storage
        )
        assert result["summary"]["received_bytes"] == sum(
            item.content.size for item in fixed.inputs
        )
        assert sum((mona_origin.body_calls - before_calls).values()) == len(
            fixed.inputs
        )
        invoke(
            mona_cli, "verify", path, "--target", restored, "--offline", storage=storage
        )
        assert path.read_bytes() == before
        verify_files(restored, fixed)
        # Restoration journals are environment-local and never inputs.
        assert {
            file for file in data_paths(restored) if not file.startswith(".mona/")
        } == {item.path for item in fixed.inputs}


def test_wf15_lab_revision_three_way_comparison_leaves_active_data_unchanged(
    tmp_path, mona_cli, mona_origin
):
    lab, research = tmp_path / "lab-standard", tmp_path / "research"
    for root in (lab, research):
        invoke(mona_cli, "init", root)
    upstream, local = (project_cli(mona_cli, root) for root in (lab, research))
    names = ("upstream", "local", "shared", "conflict")
    for name in names:
        mona_origin.payloads[f"/{name}"] = f"exact lab bytes: {name}".encode()
        upstream("add", f"{mona_origin.url}/{name}")
    upstream("sync")
    base = snapshot(lab)
    base_file = tmp_path / "standard-v1.mona.json"
    upstream("snapshot", "create", base_file)
    local("import", base_file, "--apply")
    local("sync", "--offline")
    imported = snapshot(research)
    assert imported.inputs == base.inputs
    assert imported.imports[0].snapshot_id == base.snapshot_id
    base_file.unlink()

    local("selection", "create", "local-only", "path:local")
    local("selection", "create", "shared", "path:shared")
    local("selection", "create", "research-choice", "path:conflict")
    local("sync", "--offline")
    updated = snapshot(research)
    local_files = {name: (research / name).read_bytes() for name in names}
    local_intent = (research / "mona.toml").read_bytes()
    local_snapshot = (research / "inputs.mona.json").read_bytes()
    upstream("selection", "create", "upstream-only", "path:upstream")
    upstream("selection", "create", "shared", "path:shared")
    upstream("selection", "create", "lab-choice", "path:conflict")
    # The lab independently revises bytes for one unchanged local occurrence.
    mona_origin.payloads["/upstream"] = b"revised lab bytes: upstream"
    # Rebinding promises byte identity and must reject a Content revision.
    refused = upstream(
        "update", "--allow-content-change", "--target", tmp_path / "lab-review",
        "--rebind", "upstream", state="failed",
    )
    assert any(item["code"] == "content_change_requires_approval" for item in refused["diagnostics"]), refused
    assert snapshot(lab) == base
    upstream("update", "--allow-content-change", "--target", tmp_path / "lab-review")
    revision = tmp_path / "standard-v2.mona.json"
    upstream("snapshot", "create", revision)
    latest = read_snapshot(revision)
    assert {item.path: item.content for item in latest.inputs}["upstream"] != {
        item.path: item.content for item in base.inputs
    }["upstream"]

    before = mona_origin.body_calls.copy()
    comparison = local("import", "compare", revision, "--details", "--limit", 100)
    assert comparison["summary"]["base_snapshot_id"] == base.snapshot_id
    assert comparison["summary"]["local_snapshot_id"] == updated.snapshot_id
    assert comparison["summary"]["upstream_snapshot_id"] == latest.snapshot_id
    assert comparison["summary"]["applied"] is False
    by_id = {item.id: item.path for item in imported.inputs}
    fields = {
        (by_id[row["target_input_id"]], row["field"]): row
        for row in comparison["details"]["items"]
    }
    assert {name: fields[(name, "selections")]["disposition"] for name in names} == {
        "upstream": "upstream_only",
        "local": "local_only",
        "shared": "both_same",
        "conflict": "conflict",
    }
    assert fields[("upstream", "content")]["disposition"] == "upstream_only"
    conflict = fields[("conflict", "selections")]
    assert conflict["local"]["value"] == ["research-choice"]
    assert conflict["upstream"]["value"] == ["lab-choice"]
    assert (research / "mona.toml").read_bytes() == local_intent
    assert (research / "inputs.mona.json").read_bytes() == local_snapshot
    assert {name: (research / name).read_bytes() for name in names} == local_files
    assert mona_origin.body_calls == before

    # Apply only the lab's selection edit. Decline its changed bytes and
    # retain the explicit research side of the conflicting selection.
    chosen = fields[("upstream", "selections")]["key"]
    local(
        "import",
        "compare",
        revision,
        "--apply",
        "--take-upstream",
        chosen,
        "--keep-local",
        conflict["key"],
    )
    adopted = snapshot(research)
    assert adopted.inputs == updated.inputs and adopted.dataset_id == updated.dataset_id
    assert {item.name for item in adopted.selections} == {
        "local-only",
        "upstream-only",
        "shared",
        "research-choice",
    }
    local("verify", "--offline")
    assert {name: (research / name).read_bytes() for name in names} == local_files
    assert mona_origin.body_calls == before
