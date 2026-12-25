"""Production CLI regressions for adopted membership, pins and workspace evidence."""

import json

import pytest
from lifecycle_fixtures import (
    add_study,
    cold_storage,
    project_cli,
    read_members,
    sequencing_archive,
    snapshot,
)

from mona.core.models import Content
from mona.core.pending import read_pending


def _local_fixture(cli, project, content=b"first"):
    run = project_cli(cli, project)
    run("init")
    source = project / "source"
    source.write_bytes(content)
    run("add", "local:source", "--key", "example", "--output", "data/input")
    run("sync", "--offline")
    return run, source, project / "data/input"


def _codes(result):
    return {note["code"] for note in result["diagnostics"]}


@pytest.mark.parametrize("upstream_count", [1, 3])
def test_layout_only_edit_keeps_adopted_archive_members_without_enumerating(
    tmp_path, mona_cli, mona_origin, upstream_count
):
    project = tmp_path / "study"
    run = project_cli(mona_cli, project)
    sequencing_archive(mona_origin, 2)
    run("init")
    add_study(run)
    run("sync")
    before = snapshot(project)

    sequencing_archive(mona_origin, upstream_count)
    intent = project / "mona.toml"
    intent.write_text(
        intent.read_text().replace('placement = "reads"', 'placement = "relocated"')
    )
    mona_origin.metadata_calls.clear()
    mona_origin.body_calls.clear()
    run("sync")
    after = snapshot(project)
    old, new = read_members(before), read_members(after)
    assert old.keys() == new.keys()
    assert after.dataset_id == before.dataset_id
    assert after.snapshot_id != before.snapshot_id
    assert not mona_origin.metadata_calls
    assert not mona_origin.body_calls
    for run_id, member in new.items():
        assert member.id == old[run_id].id
        assert member.path == old[run_id].path.replace("reads/", "relocated/", 1)
        assert (
            Content.from_bytes((project / member.path).read_bytes()) == member.content
        )


def test_refresh_preserves_formally_adopted_relative_placement(tmp_path, mona_cli):
    project = tmp_path / "project"
    run, source, declared = _local_fixture(mona_cli, project)
    moved = project / "moved"
    moved.mkdir()
    placed = declared.rename(moved / "input")
    run("rediscover", moved, "--apply", "--adopt-placement")
    adopted = snapshot(project)

    run("update", "--allow-content-change", "--offline")
    assert snapshot(project) == adopted
    assert not declared.exists()

    source.write_bytes(b"changed bytes")
    rejected = run("update", "--allow-content-change", "--offline", state="failed")
    assert "path_conflict" in _codes(rejected)
    revised = snapshot(project)
    assert revised.inputs[0].content == Content.from_bytes(source.read_bytes())
    assert revised.inputs[0].path == "moved/input"
    assert rejected["summary"]["completeness"]["workspace"] == "incomplete"
    assert rejected["summary"]["completeness"]["snapshot"] == "complete"
    assert placed.read_bytes() == b"first"
    assert not declared.exists()


def test_resume_pins_explicit_revision_without_rematerializing_a_released_path(
    tmp_path, mona_cli
):
    project = tmp_path / "project"
    run, source, placed = _local_fixture(mona_cli, project)
    fixed = snapshot(project)
    run("release", "--request", "example")
    source.unlink()

    partial = run("update", "--allow-content-change", "--offline", state="failed")
    assert "local_content_required" in _codes(partial)
    assert snapshot(project) == fixed
    pending = read_pending(project / "mona.pending.json")
    assert pending.unpinned == (fixed.inputs[0].id,)
    assert not placed.exists()

    source.write_bytes(b"revised")
    preview = run("resume", "--dry-run", "--offline", "--details")
    assert preview["details"]["items"][0]["action"] == "local"
    assert read_pending(project / "mona.pending.json") == pending
    assert not placed.exists()

    resumed = run("resume", "--offline", "--details")
    assert resumed["summary"]["pinned_inputs"] == 1
    assert resumed["details"]["items"][0]["action"] == "skip_released"
    assert snapshot(project).inputs[0].content == Content.from_bytes(b"revised")
    assert not (project / "mona.pending.json").exists()
    assert not placed.exists()
    run("sync", "--offline")
    assert not placed.exists()
    run("register", source)
    run("restore", project / "inputs.mona.json", "--target", project, "--offline")
    assert placed.read_bytes() == b"revised"


@pytest.mark.parametrize("head_available", [True, False])
def test_portable_pending_retains_known_size_and_rejects_drift(
    tmp_path, mona_cli, mona_origin, head_available
):
    project = tmp_path / "project"
    run = project_cli(mona_cli, project)
    mona_origin.payloads["/mutable"] = b"12345"
    run("init")
    run("add", mona_origin.url + "/mutable", "--key", "mutable")
    run("resolve", state="unresolved")
    pending = read_pending(project / "mona.pending.json")
    assert dict(pending.adopted_sizes) == {pending.unpinned[0]: 5}

    restored = tmp_path / "restored"
    restored.mkdir()
    for name in ("mona.toml", "mona.pending.json"):
        (restored / name).write_bytes((project / name).read_bytes())
    storage = cold_storage(tmp_path / "cold", mona_origin)
    continue_run = project_cli(mona_cli, restored, storage=storage)
    if not head_available:
        mona_origin.lengths_unknown.add("/mutable")
    mona_origin.payloads["/mutable"] = b"changed-length"
    result = continue_run("resume", "--no-cache", state="failed")
    expected = "pending_conflict" if head_available else "content_mismatch"
    assert expected in _codes(result)
    assert mona_origin.body_calls["/mutable"] == (0 if head_available else 1)
    assert not (restored / "inputs.mona.json").exists()
    assert read_pending(restored / "mona.pending.json") == pending
    assert not (restored / "mutable").exists()

    mona_origin.payloads["/mutable"] = b"12345"
    continue_run("resume", "--no-cache")
    assert snapshot(restored).inputs[0].content == Content.from_bytes(b"12345")


def test_adopted_size_is_covered_by_pending_integrity(tmp_path, mona_cli, mona_origin):
    project = tmp_path / "project"
    run = project_cli(mona_cli, project)
    mona_origin.payloads["/mutable"] = b"12345"
    run("init")
    run("add", mona_origin.url + "/mutable", "--key", "mutable")
    run("resolve", state="unresolved")
    path = project / "mona.pending.json"
    data = json.loads(path.read_text())
    (item_id,) = data["adopted_sizes"]
    data["adopted_sizes"][item_id] = 6
    path.write_text(json.dumps(data))
    result = run("resume", state="failed")
    assert "pending_conflict" in _codes(result)
    assert not mona_origin.body_calls


def test_verify_reports_measured_pin_and_repair_preserves_modified_bytes(
    tmp_path, mona_cli
):
    project = tmp_path / "project"
    run, source, placed = _local_fixture(mona_cli, project)
    fixed = snapshot(project)
    placed.write_bytes(b"other")
    checked = run("verify", "--details", "--limit", "1", "--offline", state="failed")
    rows = checked["details"]["items"]
    assert len(rows) == 1
    assert rows[0]["logical_input_id"] == fixed.inputs[0].id
    assert rows[0]["expected"] == Content.from_bytes(b"first").to_dict()
    assert rows[0]["measured"] == Content.from_bytes(b"other").to_dict()
    assert rows[0]["verification"] == "mismatch"
    assert any(row["path"] == str(source) for row in rows[0]["available"])
    assert checked["details"]["next_cursor"] is not None
    code, human = mona_cli("verify", "--offline", "--project", project, json_mode=False)
    assert code == 1
    assert all(
        Content.from_bytes(body).sha256 in human.err for body in (b"first", b"other")
    )

    before = {
        p.relative_to(project): p.read_bytes()
        for p in project.rglob("*")
        if p.is_file()
    }
    planned = run(
        "repair",
        "--input",
        "example",
        "--backup",
        "preserved",
        "--offline",
        "--dry-run",
    )
    assert planned["summary"]["expected_additional_bytes"] == 5
    assert planned["summary"]["applied"] is False
    assert {
        p.relative_to(project): p.read_bytes()
        for p in project.rglob("*")
        if p.is_file()
    } == before

    repaired = run(
        "repair",
        "--input",
        "example",
        "--backup",
        "preserved",
        "--source",
        source,
        "--offline",
    )
    assert repaired["summary"]["applied"] is True
    assert repaired["summary"]["snapshot_id"] == fixed.snapshot_id
    assert snapshot(project) == fixed
    assert source.read_bytes() == placed.read_bytes() == b"first"
    assert (project / "preserved").read_bytes() == b"other"
    run("verify", "--offline")


@pytest.mark.parametrize(
    ("target", "backup", "source_arg", "diagnostic"),
    [
        ("wrong", "backup", "source", "target_not_found"),
        ("example", "taken", "source", "path_conflict"),
        ("example", "link", "source", "path_conflict"),
        ("example", "linked/backup", "source", "path_conflict"),
        ("example", "backup", "link", "content_missing"),
    ],
)
def test_repair_rejects_conflicts_without_touching_any_copy(
    tmp_path, mona_cli, target, backup, source_arg, diagnostic
):
    project = tmp_path / "project"
    run, source, placed = _local_fixture(mona_cli, project)
    fixed = snapshot(project)
    placed.write_bytes(b"edited")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "untouched").write_bytes(b"outside")
    (project / "linked").symlink_to(outside, target_is_directory=True)
    (project / "link").symlink_to(source)
    (project / "taken").write_bytes(b"old backup")
    result = run(
        "repair",
        "--input",
        target,
        "--backup",
        backup,
        "--source",
        project / source_arg,
        state="failed",
    )
    assert diagnostic in _codes(result)
    assert source.read_bytes() == b"first"
    assert placed.read_bytes() == b"edited"
    assert snapshot(project) == fixed
    assert (project / "taken").read_bytes() == b"old backup"
    assert (project / "link").is_symlink()
    assert not (project / "backup").exists()
    assert sorted(item.name for item in outside.iterdir()) == ["untouched"]
    assert (outside / "untouched").read_bytes() == b"outside"


@pytest.mark.parametrize("have_snapshot", [False, True])
def test_scoped_diff_reports_an_unresolved_declared_request(
    tmp_path, mona_cli, have_snapshot
):
    project = tmp_path / "project"
    run = project_cli(mona_cli, project)
    if have_snapshot:
        _local_fixture(mona_cli, project)
    else:
        run("init")
    run("add", "local:extra", "--key", "extra")
    result = run("diff", "--request", "extra", "--details")
    rows = result["details"]["items"]
    assert [(row["request_key"], row["kind"]) for row in rows] == [
        ("extra", "request_added")
    ]
    excluded = run("diff", "--exclude-input", "extra", "--details")
    assert not excluded["details"]["items"]
    assert "target_not_found" in _codes(
        run("diff", "--request", "absent", state="failed")
    )


def test_external_snapshot_id_rejects_valid_but_unexpected_definition_before_restore(
    tmp_path, mona_cli, mona_origin
):
    project = tmp_path / "project"
    run = project_cli(mona_cli, project)
    run("init")
    mona_origin.payloads["/data"] = b"original"
    run("add", mona_origin.url + "/data", "--key", "input")
    run("sync")
    current = snapshot(project)
    alternate_dir = tmp_path / "alternate"
    alternate, _, _ = _local_fixture(mona_cli, alternate_dir)
    alternate("verify", "--offline")
    other = snapshot(alternate_dir)
    mona_origin.metadata_calls.clear()
    mona_origin.body_calls.clear()

    path = project / "inputs.mona.json"
    destination = tmp_path / "new-target"
    code, result = mona_cli(
        "restore",
        path,
        "--target",
        destination,
        "--expected-snapshot-id",
        other.snapshot_id,
    )
    assert code == 1
    assert "invalid_snapshot" in _codes(result)
    assert not destination.exists()
    assert not mona_origin.metadata_calls and not mona_origin.body_calls

    run("verify", path, "--expected-snapshot-id", current.snapshot_id, "--offline")
    code, result = mona_cli(
        "verify", path, "--expected-snapshot-id", other.snapshot_id, "--offline"
    )
    assert code == 1
    assert "invalid_snapshot" in _codes(result)
    run(
        "diff",
        path,
        alternate_dir / "inputs.mona.json",
        "--expected-snapshot-id",
        current.snapshot_id,
        "--expected-snapshot-id",
        other.snapshot_id,
    )


def test_resume_preview_and_execution_require_pending(tmp_path, mona_cli):
    project = tmp_path / "project"
    run, _, _ = _local_fixture(mona_cli, project)
    for command in (
        ("resume", "--dry-run"),
        ("plan", "--operation", "resume"),
        ("resume",),
    ):
        result = run(*command, "--offline", state="failed")
        assert _codes(result) == {"pending_missing"}


def test_imported_layout_change_reuses_adopted_relative_paths(
    tmp_path, mona_cli, mona_origin
):
    original = tmp_path / "original"
    run = project_cli(mona_cli, original)
    run("init")
    mona_origin.payloads["/data"] = b"data"
    run("add", mona_origin.url + "/data", "--key", "original")
    run("sync")

    project = tmp_path / "project"
    imported = project_cli(mona_cli, project)
    imported("init")
    imported("import", original / "inputs.mona.json", "--prefix", "imported", "--apply")
    prior = snapshot(project)
    (item,) = prior.inputs
    assert item.path == "imported/data"
    intent = project / "mona.toml"
    intent.write_text(intent.read_text() + '\nplacement = "new"\n')
    mona_origin.metadata_calls.clear()
    mona_origin.body_calls.clear()

    imported("sync", "--offline")
    after = snapshot(project)
    assert after.dataset_id == prior.dataset_id
    assert after.inputs[0].path == "new/imported/data"
    assert (project / after.inputs[0].path).read_bytes() == b"data"
    assert not mona_origin.metadata_calls and not mona_origin.body_calls


def test_layout_does_not_embed_local_source_names_in_snapshot(tmp_path, mona_cli):
    project = tmp_path / "project"
    run = project_cli(mona_cli, project)
    run("init")
    (project / "internal-source").write_bytes(b"data")
    run("add", "local:internal-source", "--key", "input", "--output", "visible/input")
    run("sync", "--offline")
    fixed = snapshot(project)
    assert b"internal-source" not in (project / "inputs.mona.json").read_bytes()

    intent = project / "mona.toml"
    intent.write_text(
        intent.read_text().replace('output = "visible/input"', 'placement = "new"')
    )
    run("sync", "--offline")
    relocated = snapshot(project)
    assert relocated.dataset_id == fixed.dataset_id
    assert relocated.inputs[0].id == fixed.inputs[0].id
    assert relocated.inputs[0].path == "new/internal-source"
    assert (project / "new/internal-source").read_bytes() == b"data"


def test_publication_omits_internal_layout_hints_across_rebinding_scope(
    tmp_path, mona_cli, mona_origin
):
    project = tmp_path / "project"
    run = project_cli(mona_cli, project)
    run("init")
    for name in ("one", "two"):
        mona_origin.payloads[f"/{name}"] = name.encode()
        run(
            "add",
            f"{mona_origin.url}/{name}",
            "--key",
            name,
            "--output",
            f"internal-{name}/file",
        )
    run("sync")
    initial = snapshot(project)
    assert all(row.layout is not None for row in initial.requests)

    output = tmp_path / "public.mona.json"
    run(
        "publish",
        "--request",
        "one",
        "--redact",
        "inputs.path",
        "--apply",
        "--output",
        output,
        "--offline",
    )
    raw = output.read_bytes()
    assert b"internal-one" not in raw and b"internal-two" not in raw
    definition = json.loads(raw)
    assert definition["dataset_id"] == initial.dataset_id
    assert len(definition["inputs"]) == 2
    assert all("layout" not in row for row in definition["requests"])
