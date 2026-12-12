from dataclasses import replace

import pytest

from mona.contracts.common import InputScope, Selector, SelectorKind
from mona.contracts.diagnostics import ErrorCode
from mona.contracts.resolution import ChangeKind, Comparison, DiffEngine, DiffRequest
from mona.contracts.storage import (
    LocatedContent,
    LookupStatus,
    StorageTier,
    StoreLookup,
)
from mona.core.binding import Binding, Child
from mona.core.intent import Intent, IntentSelection, Request
from mona.core.models import Content, LogicalInput, Selection, Source
from mona.core.snapshot import RequestResolution, Snapshot
from mona.core.state import (
    Availability,
    Ownership,
    PlacementMethod,
    Verification,
    WorkspaceEntry,
    WorkspaceState,
)
from mona.resolution.diff import UnifiedDiffEngine


def _item(identifier, path=None, source=None, data=b"original"):
    return LogicalInput(identifier, path or f"data/{identifier}", (source or Source("local"),), Content.from_bytes(data))


def _snapshot(*items, intent=None, members=None, selections=(), bindings=()):
    if intent is None:
        intent = Intent(requests=tuple(Request(item.id, "local", path=item.path) for item in items))
    if members is None:
        members = {item.id: (item.id,) for item in items}
    resolutions = tuple(RequestResolution(request.key, request.fingerprint, members[request.key])
                        for request in intent.requests)
    return Snapshot(items, resolutions, intent.fingerprint, selections, bindings)


def test_snapshot_compare_separates_rebinding_revision_and_placement():
    local = _item("sample")
    first = _snapshot(local)
    remote = Source("ena", "ERR100", "fastq", "sample.fq.gz", "https://example.org/sample.fq.gz")
    rebound = _snapshot(replace(local, sources=(remote,)))
    diff = UnifiedDiffEngine()
    assert isinstance(diff, DiffEngine)
    report = diff.compare(DiffRequest(Comparison.SNAPSHOT_SNAPSHOT, snapshot=first, other_snapshot=rebound))
    assert [change.kind for change in report.changes if change.logical_input_id == local.id] == [
        ChangeKind.SOURCE_CHANGED,
    ]
    assert rebound.inputs[0].content == local.content
    assert rebound.inputs[0].id == local.id
    assert rebound.dataset_id == first.dataset_id
    assert rebound.snapshot_id != first.snapshot_id

    revised = _snapshot(replace(rebound.inputs[0], content=Content.from_bytes(b"new"), path="v2/sample"))
    report = diff.compare(DiffRequest(Comparison.SNAPSHOT_SNAPSHOT, snapshot=rebound, other_snapshot=revised))
    assert {change.kind for change in report.changes if change.logical_input_id == local.id} == {
        ChangeKind.CONTENT_CHANGED, ChangeKind.PLACEMENT_CHANGED,
    }
    assert revised.dataset_id != rebound.dataset_id
    assert first.inputs == (local,)


def test_snapshot_compare_uses_stable_ids_and_scope_across_both_sides():
    first, second = _item("first"), _item("second")
    third = _item("third")
    before = _snapshot(first, second, selections=(Selection("pilot", (first.id,)),))
    after = _snapshot(first, third, selections=(Selection("production", (third.id,)),))
    scope = InputScope(False, (Selector(SelectorKind.SELECTION, "production"),))
    report = UnifiedDiffEngine().compare(DiffRequest(
        Comparison.SNAPSHOT_SNAPSHOT, scope=scope, snapshot=before, other_snapshot=after,
    ))
    assert all(change.logical_input_id in {None, third.id} for change in report.changes)
    assert any(change.kind is ChangeKind.REQUEST_ADDED and change.request_key == third.id for change in report.changes)
    assert any(change.kind is ChangeKind.MEMBERSHIP_CHANGED and change.logical_input_id == third.id
               for change in report.changes)
    added = next(change for change in report.changes if change.field == "selection.production")
    assert added.before.known and not added.before.present and added.after.present
    assert report.diagnostics == ()
    assert UnifiedDiffEngine().compare(DiffRequest(
        Comparison.SNAPSHOT_SNAPSHOT, snapshot=before, other_snapshot=before,
    )).changes == ()


@pytest.mark.parametrize("claim", ["absent", "matching", "different"])
def test_manual_source_change_with_cached_old_bytes_remains_unconfirmed(claim, tmp_path):
    old_source = Source("url", url="https://example.org/original")
    new_url = "https://example.org/replacement"
    item = _item("sample", source=old_source)
    old_request = Request("sample", "url", url=old_source.url)
    old_intent = Intent((old_request,))
    snapshot = _snapshot(item, intent=old_intent)
    requested_sha = {
        "absent": None,
        "matching": item.content.sha256,
        "different": Content.from_bytes(b"replacement").sha256,
    }[claim]
    previously = snapshot.to_dict()
    intent = Intent((replace(
        old_request, url=new_url, expected_checksums={} if requested_sha is None else {"sha256": requested_sha},
    ),))
    lookup = StoreLookup(
        item.id, (LocatedContent(tmp_path / "cached", StorageTier.PRIVATE_CACHE, LookupStatus.VERIFIED_RECORD,
                                 item.content),),
    )
    report = UnifiedDiffEngine().compare(DiffRequest(
        Comparison.INTENT_SNAPSHOT, intent=intent, snapshot=snapshot, reuse=(lookup,),
    ))
    assert any(change.kind is ChangeKind.SOURCE_CHANGED for change in report.changes)
    codes = {diagnostic.code for diagnostic in report.diagnostics}
    assert ErrorCode.SOURCE_UNVERIFIED in codes
    assert (ErrorCode.SOURCE_AMBIGUOUS in codes) == (claim == "absent")
    assert (ErrorCode.CONTENT_CHANGE_REQUIRES_APPROVAL in codes) == (claim == "different")
    assert not any(change.kind is ChangeKind.REUSE for change in report.changes)
    assert snapshot.to_dict() == previously


def test_intent_layout_changes_require_no_source_decision_and_relationships_are_compared():
    item = _item("sample", path="before/sample.bin")
    original = Request("sample", "local", path="original/sample.bin", output=item.path)
    intent = Intent((original,), (IntentSelection("pilot", (item.id,)),))
    snapshot = _snapshot(item, intent=intent, selections=(Selection("pilot", (item.id,)),))
    moved = replace(original, output="after/sample.bin")
    revised_intent = Intent((moved,), (IntentSelection("all", (item.id,)),))
    report = UnifiedDiffEngine().compare(DiffRequest(
        Comparison.INTENT_SNAPSHOT, intent=revised_intent, snapshot=snapshot,
    ))
    assert any(change.kind is ChangeKind.PLACEMENT_CHANGED for change in report.changes)
    assert {change.field for change in report.changes if change.kind is ChangeKind.SELECTION_CHANGED} == {
        "selection.pilot", "selection.all",
    }
    assert all(change.kind is not ChangeKind.SOURCE_CHANGED for change in report.changes)
    assert report.diagnostics == ()


def test_snapshot_binding_edits_are_distinct_from_file_changes():
    first, second = _item("one"), _item("two")
    snapshot = _snapshot(first, second)
    grouped = _snapshot(first, second, bindings=(Binding(
        "group", "OrderedGroup", (Child("member", first.id), Child("member", second.id)),
    ),))
    report = UnifiedDiffEngine().compare(DiffRequest(
        Comparison.SNAPSHOT_SNAPSHOT, snapshot=snapshot, other_snapshot=grouped,
    ))
    binding = next(change for change in report.changes if change.field == "binding.group")
    assert binding.kind is ChangeKind.BINDING_CHANGED
    assert not binding.before.present
    assert binding.after.present
    assert not any(change.kind is ChangeKind.CONTENT_CHANGED for change in report.changes)


def test_workspace_distinguishes_repair_missing_moved_conflict_release_and_unchecked():
    items = {name: _item(name) for name in ("broken", "missing", "moved", "occupied", "released", "unchecked", "ok")}
    snapshot = _snapshot(*items.values())
    state = WorkspaceState(snapshot.snapshot_id, (
        WorkspaceEntry("broken", items["broken"].path, Availability.AVAILABLE, Verification.MISMATCH, Ownership.USER),
        WorkspaceEntry("missing", items["missing"].path, Availability.MISSING, Verification.UNKNOWN),
        WorkspaceEntry("moved", "archive/moved", Availability.AVAILABLE, Verification.VERIFIED,
                       Ownership.USER, PlacementMethod.EXISTING),
        WorkspaceEntry("occupied", items["occupied"].path, Availability.CONFLICT, Verification.UNKNOWN),
        WorkspaceEntry("released", items["released"].path, Availability.MISSING, Verification.UNKNOWN, released=True),
        WorkspaceEntry("unchecked", items["unchecked"].path, Availability.AVAILABLE, Verification.NOT_CHECKED),
        WorkspaceEntry("ok", items["ok"].path, Availability.AVAILABLE, Verification.VERIFIED),
    ))
    engine = UnifiedDiffEngine()
    report = engine.compare(DiffRequest(Comparison.SNAPSHOT_WORKSPACE, snapshot=snapshot, workspace=state))
    kinds = {change.logical_input_id: change.kind for change in report.changes}
    assert kinds == {
        "broken": ChangeKind.WORKSPACE_MISMATCH,
        "missing": ChangeKind.NOT_MATERIALIZED,
        "moved": ChangeKind.WORKSPACE_MISMATCH,
        "occupied": ChangeKind.CONFLICT,
        "released": ChangeKind.RELEASED,
        "unchecked": ChangeKind.UNRESOLVABLE,
    }
    assert ErrorCode.OWNERSHIP_UNKNOWN in {note.code for note in report.diagnostics}
    stale = engine.compare(DiffRequest(
        Comparison.SNAPSHOT_WORKSPACE, snapshot=snapshot,
        workspace=WorkspaceState(_snapshot(_item("other")).snapshot_id, state.entries),
    ))
    assert any(change.logical_input_id == "ok" and change.kind is ChangeKind.UNRESOLVABLE and not change.after.known
               for change in stale.changes)


def test_missing_observation_is_unknown_and_explicit_ignored_scope_fails():
    item = _item("sample")
    snapshot = _snapshot(item)
    engine = UnifiedDiffEngine()
    request = DiffRequest(Comparison.SNAPSHOT_WORKSPACE, snapshot=snapshot)
    unobserved = engine.compare(request).changes
    recorded = engine.compare(replace(request, workspace=WorkspaceState(snapshot.snapshot_id))).changes
    assert not unobserved[0].after.known
    assert recorded[0].after.known and not recorded[0].after.present
    scoped = engine.compare(replace(request, scope=InputScope(False, (Selector(SelectorKind.RUN, "ERR000"),))))
    assert scoped.changes == ()
    assert scoped.diagnostics[0].code is ErrorCode.TARGET_NOT_FOUND


def test_content_store_uses_fixed_pin_and_separates_conditional_reuse(tmp_path):
    source = Source("url", url="https://example.org/remote")
    confirmed = _item("reusable", source=source, data=b"reuse")
    provisional = _item("provisional", source=source, data=b"maybe")
    download = _item("download", source=source, data=b"transfer")
    snapshot = _snapshot(confirmed, provisional, download)
    hits = (
        StoreLookup(download.id, (
            LocatedContent(tmp_path / "incorrect", StorageTier.PRIVATE_CACHE, LookupStatus.VERIFIED_RECORD,
                           confirmed.content),
        )),
        StoreLookup(confirmed.content.id, (
            LocatedContent(tmp_path / "correct", StorageTier.SHARED_POOL, LookupStatus.VERIFIED_RECORD,
                           confirmed.content, trusted_readonly=True),
        )),
        StoreLookup(provisional.id, (
            LocatedContent(tmp_path / "possible", StorageTier.REGISTERED, LookupStatus.NEEDS_VERIFICATION,
                           provisional.content),
        )),
    )
    engine = UnifiedDiffEngine()
    request = DiffRequest(
        Comparison.WORKSPACE_STORAGE, snapshot=snapshot, workspace=WorkspaceState(snapshot.snapshot_id), reuse=hits,
    )
    changes = engine.compare(request)
    assert changes == engine.compare(replace(request, reuse=tuple(reversed(hits))))
    verified = next(change for change in changes.changes if change.logical_input_id == confirmed.id)
    assert verified.kind is ChangeKind.REUSE and verified.after.value["eligible"] is True
    conditional = [change for change in changes.changes if change.logical_input_id == provisional.id]
    assert [change.kind for change in conditional] == [ChangeKind.REUSE, ChangeKind.DOWNLOAD]
    assert conditional[0].after.value["eligible"] is False and not conditional[1].after.known
    new = next(change for change in changes.changes if change.logical_input_id == download.id)
    assert new.kind is ChangeKind.DOWNLOAD and new.after.value == "required"
