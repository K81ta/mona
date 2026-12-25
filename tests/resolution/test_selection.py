from __future__ import annotations

from dataclasses import replace

import pytest

from mona.contracts.common import InputScope, ProjectFiles, Selector, SelectorKind
from mona.contracts.diagnostics import ErrorCode, OperationError
from mona.core.intent import Intent, IntentSelection, Request, write_intent
from mona.core.models import Content, LogicalInput, Selection, Source
from mona.core.pending import PendingResolution
from mona.core.snapshot import RequestResolution, Snapshot, write_snapshot
from mona.resolution.pending import PendingController
from mona.resolution.selection import SelectionManager, select_snapshot

from .transactions import FileProjectTransaction


def _scope(name):
    return InputScope(False, (Selector(SelectorKind.SELECTION, name),))


def _input(id_, payload):
    return LogicalInput(
        id_, f"reads/{id_}.fastq", (
            Source("ena", "ERR43", "ena_fastq", f"{id_}.fastq"),
        ), Content.from_bytes(payload) if payload is not None else None,
    )


def _snapshot(intent, inputs):
    request = intent.requests[0]
    members = {request.key: inputs}
    selections, bindings = intent.resolve_relationships(members)
    return Snapshot(
        inputs,
        (RequestResolution(request.key, request.fingerprint, tuple(item.id for item in inputs)),),
        intent.fingerprint, selections, bindings,
    )


@pytest.fixture
def selection_project(tmp_path):
    files = ProjectFiles(tmp_path)
    request = Request("run", "ena", accession="ERR43", distribution="ena_fastq")
    intent = Intent(
        (request,), (IntentSelection("pilot", ("input-A", "input-B")), IntentSelection("all", ("request:run",))),
    )
    inputs = (_input("input-A", b"one"), _input("input-B", b"two"))
    snapshot = _snapshot(intent, inputs)
    write_intent(tmp_path / files.intent, intent)
    write_snapshot(tmp_path / files.snapshot, snapshot)
    for item, payload in zip(inputs, (b"one", b"two"), strict=True):
        actual = tmp_path / item.path
        actual.parent.mkdir(exist_ok=True)
        actual.write_bytes(payload)
    transaction = FileProjectTransaction()
    return transaction, files, SelectionManager(transaction), snapshot


def test_at25_remove_one_membership_retains_other_selection_data_and_prior_snapshot(selection_project):
    txn, files, manager, snapshot = selection_project
    project = txn.view(files)
    before = (files.root / files.snapshot).read_bytes()
    modified = manager.remove_members(project, "pilot", ("input-A",))
    assert [item.name for item in manager.list(modified)] == ["all", "pilot"]
    assert manager.members(modified, "all") == ("input-A", "input-B")
    assert manager.members(modified, "pilot") == ("input-B",)
    assert (files.root / files.snapshot).read_bytes() == before
    assert (files.root / "reads/input-A.fastq").read_bytes() == b"one"
    assert (files.root / "reads/input-B.fastq").read_bytes() == b"two"
    current = _snapshot(modified.intent, snapshot.inputs)
    assert current.dataset_id == snapshot.dataset_id
    assert current.snapshot_id != snapshot.snapshot_id
    partial = select_snapshot(current, _scope("pilot"))
    assert [item.id for item in partial.inputs] == ["input-B"]
    assert {item.name for item in partial.selections} == {"all", "pilot"}
    assert txn.view(files).intent == modified.intent


def test_selection_crud_and_concrete_removal_from_an_adopted_request(selection_project):
    txn, files, manager, snapshot = selection_project
    project = txn.view(files)
    original_dataset = snapshot.dataset_id
    project = manager.create(project, "review", ("request:run#input-A.fastq",))
    assert manager.members(project, "review") == ("input-A",)
    project = manager.add_members(project, "review", ("input-B",))
    assert manager.members(project, "review") == ("input-A", "input-B")
    project = manager.replace_members(project, "review", ("input-A",))
    project = manager.rename(project, "review", "renamed")
    assert manager.get(project, "renamed").members == ("input-A",)
    project = manager.remove_members(project, "all", ("input-A",))
    assert manager.get(project, "all").members == ("input-B",)
    project = manager.delete(project, "renamed")
    assert [item.name for item in manager.list(project)] == ["all", "pilot"]
    assert _snapshot(project.intent, snapshot.inputs).dataset_id == original_dataset

    for name, refs in (("unknown", ("missing-input",)), ("member", ("request:run#missing",)),
                       ("request", ("request:missing",)), ("all", ())):
        with pytest.raises(OperationError) as raised:
            manager.create(project, name, refs)
        assert raised.value.diagnostic.code is ErrorCode.INVALID_SELECTION
    with pytest.raises(OperationError) as bad_removal:
        manager.remove_members(project, "all", ("input-A",))
    assert bad_removal.value.diagnostic.code is ErrorCode.INVALID_SELECTION


def test_selection_transactions_reject_changed_project_bytes(selection_project):
    txn, files, manager, _ = selection_project
    project = txn.view(files)
    intent_file = files.root / files.intent
    original = intent_file.read_text()
    intent_file.write_text(original + "\n# concurrent edit\n")
    with pytest.raises(OperationError) as rejected:
        manager.create(project, "new")
    assert rejected.value.diagnostic.code is ErrorCode.PROJECT_CHANGED
    assert intent_file.read_text() == original + "\n# concurrent edit\n"


def test_explicit_selection_updates_a_consistent_pending_in_same_transaction(selection_project):
    txn, files, manager, snapshot = selection_project
    project = txn.view(files)
    inputs = (*snapshot.inputs, _input("input-C", None))
    request = project.intent.requests[0]
    selections, bindings = project.intent.resolve_relationships({request.key: inputs})
    checkpoint = PendingResolution(
        inputs, (RequestResolution(request.key, request.fingerprint, tuple(item.id for item in inputs)),),
        project.intent.fingerprint, snapshot.snapshot_id, selections, bindings,
    )
    project = PendingController(txn).adopt(project, checkpoint)
    previous = (files.root / files.snapshot).read_bytes()
    modified = manager.remove_members(project, "pilot", ("input-A",))
    assert modified.pending.inputs == checkpoint.inputs
    assert modified.pending.requests == checkpoint.requests
    assert modified.pending.unpinned == ("input-C",)
    assert modified.intent.pending_id == modified.pending.pending_id != checkpoint.pending_id
    assert modified.intent.pending_record_id == modified.pending.record_id != checkpoint.record_id
    assert modified.pending.intent_fingerprint == modified.intent.fingerprint
    assert Selection("pilot", ("input-B",)) in modified.pending.selections
    assert (files.root / files.snapshot).read_bytes() == previous
    assert txn.view(files) == modified
    with pytest.raises(OperationError) as changed:
        manually_edited = replace(modified, intent=modified.intent.without_selections(("pilot",)))
        manager.delete(manually_edited, "all")
    assert changed.value.diagnostic.code is ErrorCode.PENDING_CONFLICT


def test_a_snapshot_input_with_no_remaining_request_cannot_be_selected(selection_project):
    txn, files, manager, _ = selection_project
    old = txn.view(files)
    intent = old.intent.without_selections(("all", "pilot")).without_requests(("run",))
    write_intent(files.root / files.intent, intent, overwrite=True)
    current = txn.view(files)
    with pytest.raises(OperationError) as rejected:
        manager.create(current, "stale-input", ("input-A",))
    assert rejected.value.diagnostic.code is ErrorCode.INVALID_SELECTION
    assert txn.view(files).snapshot == current.snapshot
