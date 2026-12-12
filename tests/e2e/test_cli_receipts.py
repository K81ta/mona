"""CLI receipts identify committed effects and report the scope of status totals."""


from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError
from mona.contracts.storage import StoreQuery
from mona.core.models import Content
from mona.core.snapshot import read_snapshot
from mona.core.state import Ownership, read_state
from mona.resolution.execution import SyncExecutor


def _project(tmp_path, mona_cli, name="project"):
    root = tmp_path / name
    assert mona_cli("init", root)[0] == 0

    def run(*args, **options):
        return mona_cli("--project", root, *args, **options)

    return root, run


def _add(root, run, stem, content=b"valid"):
    (root / stem).write_bytes(content)
    assert run("add", f"local:{stem}", "--output", f"placed/{stem}")[0] == 0


def _applied(result, field):
    return [row for row in result["delta"]["changes"] if row["field"] == field]


def test_sync_delta_records_the_first_install_and_no_changes_for_a_repeat(tmp_path, mona_cli):
    root, run = _project(tmp_path, mona_cli)
    _add(root, run, "one")
    code, first = run("sync", "--offline", "--details")
    assert code == 0
    (item,) = read_snapshot(root / "inputs.mona.json").inputs
    assert first["delta"]["before"]["snapshot_id"] is None
    assert first["delta"]["after"]["snapshot_id"]
    assert _applied(first, "snapshot.snapshot_id")
    installed, = _applied(first, "workspace.placement")
    assert (installed["comparison"], installed["kind"]) == ("committed_workspace", "placement_installed")
    assert installed["logical_input_id"] == item.id
    assert installed["before"] == {"known": True, "present": False, "value": None}
    assert installed["after"]["value"]["path"] == item.path
    assert first["summary"]["changes"] == len(first["delta"]["changes"]) > 0

    code, repeated = run("sync", "--offline", "--details")
    assert code == 0
    assert repeated["delta"]["before"] == repeated["delta"]["after"]
    assert repeated["summary"]["changes"] == 0
    assert repeated["delta"]["changes"] == []
    assert repeated["details"]["items"][0]["action"] == "keep"
    assert all(row.get("phase") != "committed" for row in repeated["details"]["items"])

    code, verified = run("verify", "--offline", "--details")
    assert code == 0
    assert verified["delta"]["changes"] == []
    assert verified["details"]["items"][0]["verification"] == "verified"


def test_blocked_action_cannot_claim_compensating_change(tmp_path, mona_cli, mona_origin):
    root, run = _project(tmp_path, mona_cli)
    mona_origin.payloads["/one"] = b"valid"
    assert run("add", mona_origin.url + "/one")[0] == 0
    code, result = run("sync", "--max-download-bytes", "0", "--details")
    assert code == 1 and result["status"] == "failed"
    assert any(row["code"] == "budget_exceeded" for row in result["diagnostics"])
    assert result["delta"]["before"] == result["delta"]["after"]
    assert result["summary"]["changes"] == 0
    assert result["delta"]["changes"] == []
    assert not (root / "inputs.mona.json").exists()
    assert not (root / "one").exists()
    assert not mona_origin.body_calls


def test_partial_operation_keeps_its_committed_receipts_and_preserves_conflicting_file(tmp_path, mona_cli):
    root, run = _project(tmp_path, mona_cli)
    _add(root, run, "one")
    _add(root, run, "two")
    (root / "placed").mkdir()
    # The occupied input has the pinned size, so its conflict becomes
    # measurable after planning. The other input can be placed normally.
    conflicting = root / "placed" / "two"
    conflicting.write_bytes(b"other")
    code, outcome = run("sync", "--offline", "--details")
    assert (code, outcome["status"]) == (3, "partial"), outcome
    assert outcome["summary"]["unplaced_inputs"] == 1
    assert (root / "placed" / "one").read_bytes() == b"valid"
    assert conflicting.read_bytes() == b"other"
    placed, = _applied(outcome, "workspace.placement")
    assert placed["after"]["value"]["path"] == "placed/one"
    assert len(read_snapshot(root / "inputs.mona.json").inputs) == 2


def test_status_separates_released_missing_and_unresolved_intended_scope(tmp_path, mona_cli):
    root, run = _project(tmp_path, mona_cli)
    _add(root, run, "first")
    _add(root, run, "second")
    assert run("sync", "--offline")[0] == 0
    assert run("release", "--input", "first")[0] == 0
    code, released_only = run("status", "--offline", "--request", "first")
    assert code == 0
    summary = released_only["summary"]
    assert (summary["available_inputs"], summary["missing_inputs"], summary["released_inputs"]) == (0, 0, 1)
    assert summary["assessed"]["scope"] == "snapshot"
    assert not any(step == "mona sync" for step in summary["next_steps"])
    assert any("mona restore" in step and "--input" in step for step in summary["next_steps"])
    code, human = run("status", "--offline", "--request", "first", json_mode=False)
    assert code == 0 and "0 missing, 1 intentionally released" in human.out

    (root / "placed" / "second").unlink()
    code, mixed = run("status", "--offline")
    assert code == 0
    assert mixed["summary"]["missing_inputs"] == mixed["summary"]["released_inputs"] == 1
    assert mixed["summary"]["next_steps"][0] == "mona sync"
    assert "mona restore" in mixed["summary"]["next_steps"][1]
    _add(root, run, "third")
    code, dirty = run("status", "--offline", "--details")
    assert (code, dirty["status"]) == (4, "unresolved")
    summary = dirty["summary"]
    assert summary["intended_scope_resolved"] is False
    assert all(summary[key] is None for key in (
        "available_inputs", "missing_inputs", "released_inputs", "new_download_bytes", "reusable_bytes", "logical_inputs",
    ))
    assert summary["assessed"]["released_inputs"] == summary["assessed"]["missing_inputs"] == 1
    assert summary["assessed"]["available_inputs"] == 0
    code, human = run("status", "--offline", json_mode=False)
    assert code == 4
    assert "Current Intent totals are unknown. Assessed Snapshot: 0 available, 1 missing, 1 intentionally released" in human.err


def test_restore_clears_release_for_existing_verified_bytes_without_taking_ownership(tmp_path, mona_cli):
    root, run = _project(tmp_path, mona_cli)
    _add(root, run, "one")
    assert run("sync", "--offline")[0] == 0
    assert run("release", "--input", "one")[0] == 0
    destination = root / "placed" / "one"
    destination.write_bytes(b"valid")
    path = root / "inputs.mona.json"
    code, restored = run("restore", path, "--offline", "--details")
    assert code == 0, restored
    (change,) = _applied(restored, "workspace.released")
    assert change["before"]["value"] is True and change["after"]["value"] is False
    assert _applied(restored, "workspace.placement") == []
    assert restored["details"]["items"][0]["release_cleared"]
    (row,) = read_state(root).entries
    assert row.ownership is not Ownership.MONA
    assert destination.read_bytes() == b"valid"


def test_a_late_checkpoint_error_retains_the_published_receipt(tmp_path, mona_cli, mona_origin, monkeypatch):
    root, run = _project(tmp_path, mona_cli)
    payload = b"preexisting content"
    expected = Content.from_bytes(payload)
    mona_origin.payloads["/warm"] = payload
    with mona_cli.cache.writer(StoreQuery("fixture", expected)) as writer:
        writer.staging_path.write_bytes(payload)
        writer.commit(expected)
    assert run("add", mona_origin.url + "/warm", "--sha256", expected.sha256)[0] == 0
    pin = SyncExecutor._pin_pending

    def fail_checkpoint(executor, project, items, located, scopes):
        if located:
            assert (root / "warm").read_bytes() == payload
            raise OperationError(Diagnostic(ErrorCode.IO_ERROR, "Fixture rejected the final checkpoint."))
        return pin(executor, project, items, located, scopes)

    with monkeypatch.context() as failure:
        failure.setattr(SyncExecutor, "_pin_pending", fail_checkpoint)
        code, result = run("sync", "--method", "copy")
    assert (code, result["status"]) == (3, "partial"), result
    installed, = _applied(result, "workspace.placement")
    assert installed["after"]["value"]["content"] == expected.to_dict()
    assert result["delta"]["after"]["snapshot_id"] is None
    assert result["delta"]["after"]["pending_id"]
    assert not (root / "inputs.mona.json").exists()
    assert run("resume", "--method", "copy")[0] == 0
    assert read_snapshot(root / "inputs.mona.json").inputs[0].content == expected
    assert not mona_origin.body_calls
