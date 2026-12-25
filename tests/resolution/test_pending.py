from __future__ import annotations

from dataclasses import replace
from shutil import copyfile

import pytest

from mona.contracts.common import (
    InputScope,
    ProjectFiles,
    Selector,
    SelectorKind,
    WritePurpose,
    WriteScope,
)
from mona.contracts.diagnostics import ErrorCode, OperationError
from mona.contracts.resolution import ContentPin
from mona.contracts.resolution import PendingController as PendingControllerPort
from mona.contracts.storage import ProjectMutation, ProjectTransaction
from mona.core.canonical import ValidationError
from mona.core.intent import Intent, Request, read_intent, write_intent
from mona.core.models import Content, LogicalInput, Source
from mona.core.pending import PendingResolution, read_pending, write_pending
from mona.core.snapshot import RequestResolution, read_snapshot, write_snapshot
from mona.resolution.pending import PendingController

from .transactions import FileProjectTransaction


def _input(index, *, pinned=False):
    run = f"ERR{index}"
    member = f"{run}.fastq.gz"
    source = Source("ena", run, "ena_fastq", member, metadata={"geo_series": "GSE1", "run": run})
    return LogicalInput(f"input-{index}", f"reads/{member}", (source,), _pin(index).content if pinned else None)


def _pin(index):
    return ContentPin(f"input-{index}", Content.from_bytes(f"bytes-{index}".encode()))


def _record(intent, inputs, *, base=None):
    req = intent.requests[0]
    inputs = tuple(inputs)
    return PendingResolution(
        inputs, (RequestResolution(req.key, req.fingerprint, tuple(item.id for item in inputs)),),
        intent.fingerprint, base_snapshot_id=base.snapshot_id if base is not None else None,
    )


def _scope(*indices):
    return InputScope(False, tuple(Selector(SelectorKind.RUN, f"ERR{index}") for index in indices))


def _assert_error(raised, code):
    assert raised.value.diagnostic.code is code


@pytest.fixture
def project(tmp_path):
    files = ProjectFiles(tmp_path)
    intent = Intent((Request("reads", "geo", accession="GSE1", distribution="ena_fastq"),))
    write_intent(tmp_path / files.intent, intent)
    tx = FileProjectTransaction()
    ctl = PendingController(tx)
    assert isinstance(tx, ProjectTransaction)
    assert isinstance(ctl, PendingControllerPort)
    return files, intent, tx, ctl


def test_at24_partial_snapshot_uses_explicit_pinned_scope_and_preserves_prior_snapshot(project):
    files, intent, tx, ctl = project
    previous = _record(intent, (_input(1, pinned=True),)).promote()
    write_snapshot(files.root / files.snapshot, previous)
    old_snapshot_bytes = (files.root / files.snapshot).read_bytes()
    original_intent = files.root / files.intent
    original_intent.write_text("# project owner\n" + original_intent.read_text())
    pending = _record(intent, (_input(i) for i in range(1, 101)), base=previous)
    adopted = ctl.adopt(tx.view(files), pending)
    progressed = ctl.pin(adopted, (_pin(1), _pin(2)))
    assert progressed.pending.pending_id == adopted.pending.pending_id
    assert progressed.pending.record_id != adopted.pending.record_id
    assert progressed.pending.unpinned == tuple(item.id for item in pending.inputs if item.id not in {
        "input-1", "input-2",
    })
    assert tx.view(files) == progressed
    assert progressed.workspace is None
    assert (files.root / files.snapshot).read_bytes() == old_snapshot_bytes

    revision = progressed.revision
    partial = ctl.partial_snapshot(progressed, _scope(1, 2))
    assert {item.id for item in partial.inputs} == {"input-1", "input-2"}
    assert all(item.content is not None for item in partial.inputs)
    assert set(partial.requests[0].members) == {"input-1", "input-2"}
    partial_path = files.root / "trial.mona.json"
    write_snapshot(partial_path, partial)
    assert read_snapshot(partial_path) == partial
    assert tx.revision(files) == revision
    with pytest.raises(OperationError) as exc:
        ctl.partial_snapshot(progressed, InputScope())
    _assert_error(exc, ErrorCode.UNPINNED_INPUT)
    with pytest.raises(OperationError) as exc:
        ctl.promote(progressed)
    _assert_error(exc, ErrorCode.UNPINNED_INPUT)

    completed = ctl.pin(progressed, tuple(_pin(i) for i in range(3, 101)))
    assert len(completed.snapshot.inputs) == 100
    assert all(item.content is not None for item in completed.snapshot.inputs)
    assert tx.view(files) == completed
    assert tx.view(files).snapshot != previous
    assert "# project owner" in original_intent.read_text()
    assert completed.intent.pending_id is None and completed.intent.pending_record_id is None
    assert not (files.root / files.pending).exists()
    assert completed.workspace is None


def test_at48_known_pins_write_snapshot_directly_without_pending_even_if_nothing_is_placed(project):
    files, intent, tx, ctl = project
    known = _record(intent, (_input(1, pinned=True), _input(2, pinned=True)))
    original = tx.view(files)
    assert ctl.validate(original) is None
    complete = ctl.adopt(original, known)
    assert complete.workspace is None
    assert complete.pending is None
    assert complete.snapshot == known.promote()
    assert tx.view(files) == complete
    assert {path.name for path in files.root.iterdir() if path.is_file()} == {files.intent, files.snapshot}
    writes = tx.commits[-1][2]
    assert writes.pending is None and writes.intent is None and not writes.clear_pending


def test_at48_missing_stale_forged_and_orphaned_pending_are_rejected(project):
    files, intent, tx, ctl = project
    pending = _record(intent, (_input(1), _input(2), _input(3)))
    adopted = ctl.adopt(tx.view(files), pending)
    advanced = ctl.pin(adopted, (_pin(1),))
    path = files.root / files.pending
    raw = path.read_bytes()
    with pytest.raises(ValidationError, match="not a snapshot"):
        read_snapshot(path)
    assert read_pending(path) == advanced.pending

    path.unlink()
    with pytest.raises(OperationError) as exc:
        tx.view(files)
    _assert_error(exc, ErrorCode.PENDING_MISSING)
    write_pending(path, pending)
    with pytest.raises(OperationError) as exc:
        tx.view(files)
    _assert_error(exc, ErrorCode.PENDING_CONFLICT)
    path.write_bytes(raw.replace(b'"input-1"', b'"corrupted"'))
    with pytest.raises(OperationError) as exc:
        tx.view(files)
    _assert_error(exc, ErrorCode.PENDING_CONFLICT)
    path.write_bytes(raw)
    write_intent(files.root / files.intent, intent, overwrite=True)
    with pytest.raises(OperationError) as exc:
        tx.view(files)
    _assert_error(exc, ErrorCode.PENDING_CONFLICT)


def test_at48_pending_rejects_edited_intent_and_changed_base_snapshot(project):
    files, intent, tx, ctl = project
    previous = _record(intent, (_input(1, pinned=True),)).promote()
    write_snapshot(files.root / files.snapshot, previous)
    pending = _record(intent, (_input(1), _input(2)), base=previous)
    adopted = ctl.adopt(tx.view(files), pending)
    edited = adopted.intent.with_request(replace(intent.requests[0], runs=("ERR1",)))
    write_intent(files.root / files.intent, edited, overwrite=True)
    with pytest.raises(OperationError) as exc:
        tx.view(files)
    _assert_error(exc, ErrorCode.PENDING_CONFLICT)
    write_intent(files.root / files.intent, adopted.intent, overwrite=True)
    other = _record(intent, (_input(2, pinned=True),)).promote()
    write_snapshot(files.root / files.snapshot, other, overwrite=True)
    with pytest.raises(OperationError) as exc:
        tx.view(files)
    _assert_error(exc, ErrorCode.PENDING_CONFLICT)


def test_at48_incomplete_project_view_cannot_overwrite_observed_documents(project):
    files, intent, tx, ctl = project
    previous = _record(intent, (_input(1, pinned=True),)).promote()
    write_snapshot(files.root / files.snapshot, previous)
    pending = _record(intent, (_input(1, pinned=True), _input(2)), base=previous)
    base = tx.view(files)
    with pytest.raises(OperationError) as exc:
        ctl.adopt(replace(base, snapshot=None), pending)
    _assert_error(exc, ErrorCode.INVALID_SNAPSHOT)
    assert tx.revision(files) == base.revision
    active = ctl.adopt(base, pending)
    forged_view = replace(active, intent=intent, pending=None)
    with pytest.raises(OperationError) as exc:
        ctl.adopt(forged_view, pending)
    _assert_error(exc, ErrorCode.PENDING_CONFLICT)
    assert tx.revision(files) == active.revision


def test_project_loader_refuses_to_follow_symlinks_for_shared_files(project):
    files, _, tx, _ = project
    path = files.root / files.intent
    other = files.root / "other.toml"
    path.rename(other)
    path.symlink_to(other)
    with pytest.raises(OperationError) as exc:
        tx.view(files)
    _assert_error(exc, ErrorCode.INVALID_PATH)


def test_pins_conflicts_and_concurrent_changes_do_not_replace_old_metadata(project):
    files, intent, tx, ctl = project
    pending = _record(intent, (_input(1, pinned=True), _input(2)))
    project_view = ctl.adopt(tx.view(files), pending)
    for pins, code in (
        ((_pin(3),), ErrorCode.PENDING_CONFLICT),
        ((_pin(2), _pin(2)), ErrorCode.INVALID_ARGUMENT),
        ((replace(_pin(1), content=_pin(2).content),), ErrorCode.PENDING_CONFLICT),
    ):
        with pytest.raises(OperationError) as exc:
            ctl.pin(project_view, pins)
        _assert_error(exc, code)
        assert tx.revision(files) == project_view.revision
    scope = WriteScope(files.root, (files.snapshot,), purpose=WritePurpose.PROJECT_METADATA)
    with pytest.raises(OperationError) as exc:
        ctl.pin(project_view, (_pin(2),), write_scopes=(scope,))
    _assert_error(exc, ErrorCode.APPROVAL_MISMATCH)
    with (files.root / files.intent).open("a") as stream:
        stream.write("\n# edited after the view was loaded\n")
    with pytest.raises(OperationError) as exc:
        ctl.pin(project_view, (_pin(2),))
    _assert_error(exc, ErrorCode.PROJECT_CHANGED)
    assert read_pending(files.root / files.pending) == pending
    assert not (files.root / files.snapshot).exists()


@pytest.mark.parametrize(
    ("phase", "after", "portable_error"),
    [
        ("adopt", 0, None), ("adopt", 1, ErrorCode.PENDING_CONFLICT), ("adopt", 2, None),
        ("progress", 0, None), ("progress", 1, ErrorCode.PENDING_CONFLICT), ("progress", 2, None),
        ("promote", 0, None), ("promote", 1, ErrorCode.PENDING_CONFLICT),
        ("promote", 2, ErrorCode.PENDING_CONFLICT), ("promote", 3, None),
    ],
)
def test_at54_checkpoint_interruption_recovers_only_journaled_membership(project, phase, after, portable_error):
    files, intent, tx, ctl = project
    previous = _record(intent, (_input(1, pinned=True),)).promote()
    write_snapshot(files.root / files.snapshot, previous)
    pending = _record(intent, (_input(1, pinned=True), _input(2), _input(3)), base=previous)
    state = tx.view(files)
    if phase in {"progress", "promote"}:
        state = ctl.adopt(state, pending)
    if phase == "promote":
        state = ctl.pin(state, (_pin(2),))

    tx.fail_after = after
    with pytest.raises(InterruptedError):
        if phase == "adopt":
            ctl.adopt(state, pending)
        else:
            ctl.pin(state, (_pin(2 if phase == "progress" else 3),))

    if portable_error is not None:
        destination = files.root / "portable-copy"
        destination.mkdir()
        for name in (files.intent, files.snapshot, files.pending):
            if (files.root / name).exists():
                copyfile(files.root / name, destination / name)
        with pytest.raises(OperationError) as exc:
            FileProjectTransaction().view(ProjectFiles(destination))
        _assert_error(exc, portable_error)
        assert not (destination / ".mona").exists()

    reopened = FileProjectTransaction()
    with pytest.raises(OperationError) as exc:
        reopened.view(files)
    _assert_error(exc, ErrorCode.RECOVERY_REQUIRED)
    report = reopened.recover(files)
    assert report.recovered
    recovered = reopened.view(files)
    assert report.revision == recovered.revision
    assert not reopened.recover(files).recovered
    if phase == "promote":
        assert recovered.pending is None
        assert tuple(item.id for item in recovered.snapshot.inputs) == ("input-1", "input-2", "input-3")
        assert recovered.intent.pending_id is None
    else:
        assert recovered.pending.pending_id == pending.pending_id
        assert recovered.pending.unpinned == (("input-2", "input-3") if phase == "adopt" else ("input-3",))
        assert recovered.snapshot == previous


def test_at54_recovery_refuses_unjournaled_intent_edit(project):
    files, intent, tx, ctl = project
    pending = _record(intent, (_input(1), _input(2)))
    state = tx.view(files)
    tx.fail_after = 1
    with pytest.raises(InterruptedError):
        ctl.adopt(state, pending)
    path = files.root / files.intent
    with path.open("a") as stream:
        stream.write("\n# independent edit\n")
    modified = path.read_bytes()
    with pytest.raises(OperationError) as exc:
        FileProjectTransaction().recover(files)
    _assert_error(exc, ErrorCode.PROJECT_CHANGED)
    assert path.read_bytes() == modified
    assert read_pending(files.root / files.pending) == pending


@pytest.mark.parametrize("after", [0, 1])
def test_at54_intent_only_change_has_a_recoverable_byte_revision(project, after):
    files, intent, tx, _ = project
    state = tx.view(files)
    edited = intent.with_request(replace(intent.requests[0], runs=("ERR1",)))
    tx.fail_after = after
    with pytest.raises(InterruptedError), tx.begin(files, expected=state.revision) as session:
        session.stage(ProjectMutation(intent=edited))
        session.commit()
    reopened = FileProjectTransaction()
    report = reopened.recover(files)
    assert report.recovered
    assert read_intent(files.root / files.intent) == edited
    assert reopened.revision(files) == report.revision
