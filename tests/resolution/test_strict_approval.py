from dataclasses import replace

import pytest

from mona.contracts.common import (
    InputScope,
    ProjectFiles,
    Selector,
    SelectorKind,
    WritePurpose,
)
from mona.contracts.diagnostics import ErrorCode
from mona.contracts.resolution import (
    Approval,
    ApprovalLimits,
    PlanOperation,
    PlanRequest,
)
from mona.contracts.sources import (
    Distribution,
    DistributionEvidence,
    DistributionSet,
    ResolutionStatus,
)
from mona.core.binding import Binding, Child
from mona.core.intent import Intent, Request, write_intent
from mona.core.models import Content, LogicalInput, Source
from mona.core.snapshot import RequestResolution, Snapshot
from mona.resolution.execution import SyncExecutor
from mona.resolution.pending import PendingController
from mona.resolution.planning import ResolutionPlanner, StrictApproval

from .doubles import (
    MemoryMaterializer,
    MemoryProvider,
    MemoryProviders,
    MemoryStorage,
    MemoryTransfer,
)
from .transactions import FileProjectTransaction


@pytest.fixture
def frozen_restore(tmp_path):
    requests = tuple(Request(name, "url", url=f"https://example.org/{name}.bin") for name in ("a", "b"))
    sources = tuple(Source("url", url=request.url) for request in requests)
    objects = dict(zip(sources, (b"A" * 30, b"B" * 50), strict=True))
    items = tuple(LogicalInput(
        request.key, f"data/{request.key}.bin", (source,), Content.from_bytes(objects[source]),
    ) for request, source in zip(requests, sources, strict=True))
    intent = Intent(requests)
    snapshot = Snapshot(items, tuple(RequestResolution(
        request.key, request.fingerprint, (request.key,),
    ) for request in requests), intent.fingerprint)
    storage = MemoryStorage()
    materializer = MemoryMaterializer(storage)
    provider = MemoryProvider("url", {}, objects)
    transfer = MemoryTransfer(objects)
    staging = tmp_path / "staging"
    staging.mkdir()
    planner = ResolutionPlanner(
        MemoryProviders(provider), storage, materializer=materializer, staging_root=staging,
    )
    executor = SyncExecutor(planner, transfer)
    request = PlanRequest(PlanOperation.RESTORE, snapshot=snapshot, target=tmp_path / "restore")
    return request, planner, executor, provider, transfer, materializer


def _codes(result):
    return {diagnostic.code for diagnostic in result.diagnostics}


@pytest.mark.parametrize("lost_mode", ["removed", "corrupted"])
def test_at17_loss_of_a_cache_hit_cannot_expand_the_approved_download(tmp_path, frozen_restore, lost_mode):
    request, planner, executor, provider, transfer, materializer = frozen_restore
    a, b = request.snapshot.inputs
    cached = planner.storage.add(tmp_path / "cached-a", provider.objects[a.sources[0]])
    plan = planner.plan(request)
    assert plan.totals.new_download_bytes == b.content.size
    approval = StrictApproval()
    assert isinstance(approval, Approval)
    permitted = approval.issue(plan, limits=ApprovalLimits(b.content.size))
    if lost_mode == "removed":
        cached.path.unlink()
    else:
        cached.path.write_bytes(b"X" * a.content.size)
    replacement = planner.plan(request)
    assert replacement.semantics.id == plan.semantics.id
    if lost_mode == "removed":
        assert replacement.totals.new_download_bytes == a.content.size + b.content.size
    else:
        # A metadata-only estimate can still hold the old index record.
        assert replacement.totals.new_download_bytes == b.content.size
    result = executor.execute(plan, approval=permitted)
    assert ErrorCode.BUDGET_EXCEEDED in _codes(result)
    assert result.received_bytes == 0
    assert not transfer.calls and not materializer.materialize_calls
    assert not request.target.exists()


def test_at51_verified_cache_gain_can_reduce_approved_download_without_changing_writes(tmp_path, frozen_restore):
    request, planner, executor, provider, transfer, materializer = frozen_restore
    a, b = request.snapshot.inputs
    plan = planner.plan(request)
    assert plan.totals.new_download_bytes == a.content.size + b.content.size
    permitted = StrictApproval().issue(plan, limits=ApprovalLimits(
        plan.totals.new_download_bytes, plan.totals.additional_storage_bytes, plan.totals.temporary_bytes,
    ))
    planner.storage.add(tmp_path / "cached-a", provider.objects[a.sources[0]])
    lower = planner.plan(request)
    assert lower.semantics.id == plan.semantics.id
    assert lower.totals.new_download_bytes == b.content.size
    result = executor.execute(plan, approval=permitted)
    assert result.materialization is not None and result.materialization.complete, result
    assert result.received_bytes == b.content.size
    assert [call.source for call in transfer.calls] == [b.sources[0]]
    assert len(materializer.materialize_calls) == 1
    for item in (a, b):
        assert (request.target / item.path).read_bytes() == provider.objects[item.sources[0]]


@pytest.mark.parametrize("change", ["target", "placement", "binding", "write_scope"])
def test_at51_strict_approval_refuses_destinations_relationships_or_write_scope_changes(
    tmp_path, frozen_restore, change,
):
    request, planner, executor, _, transfer, materializer = frozen_restore
    old = planner.plan(request)
    permitted = StrictApproval().issue(old, limits=ApprovalLimits(old.totals.new_download_bytes))
    snapshot = request.snapshot
    if change == "target":
        request = replace(request, target=tmp_path / "other-target")
    elif change == "placement":
        updated = (replace(snapshot.inputs[0], path="other/relative.bin"), *snapshot.inputs[1:])
        snapshot = replace(snapshot, inputs=updated)
        request = replace(request, snapshot=snapshot)
    elif change == "binding":
        binding = Binding("ordered", "OrderedGroup", tuple(Child("member", item.id) for item in snapshot.inputs))
        snapshot = replace(snapshot, bindings=(binding,))
        request = replace(request, snapshot=snapshot)
    else:
        planner.staging_root = tmp_path / "other-staging"
    changed = planner.plan(request)
    if change == "write_scope":
        assert old.semantics.inputs == changed.semantics.inputs
        old_scope, new_scope = (next(scope for scope in plan.semantics.write_scopes if scope.purpose is WritePurpose.STAGING)
                                for plan in (old, changed))
        assert old_scope.paths == new_scope.paths and old_scope.root != new_scope.root
    assert old.totals.new_download_bytes == changed.totals.new_download_bytes
    assert old.semantics.id != changed.semantics.id
    result = executor.execute(changed, approval=permitted)
    assert ErrorCode.APPROVAL_MISMATCH in _codes(result)
    assert not transfer.calls and not materializer.materialize_calls
    assert not request.target.exists()


@pytest.mark.parametrize("catalogue_indices", [(0, 2), (0, 1, 2)], ids=["same-size-replacement", "addition"])
def test_at51_revalidates_changed_upstream_membership_before_any_write(tmp_path, catalogue_indices):
    root, staging = (tmp_path / name for name in ("project", "staging"))
    root.mkdir()
    staging.mkdir()
    files = ProjectFiles(root)
    declared = Request("runs", "ena", accession="PRJEB200")
    intent = Intent((declared,))
    write_intent(root / files.intent, intent)
    before = (root / files.intent).read_bytes()
    distributions = []
    objects = {}
    for index in range(3):
        accession = f"ERR200{index}"
        member = f"{accession}.fq.gz"
        source = Source("ena", accession, "fastq", member, metadata={"bioproject": "PRJEB200", "run": accession})
        objects[source] = bytes([index]) * 10
        distributions.append(Distribution(source, DistributionEvidence(size=10), f"reads/{member}"))
    provider = MemoryProvider("ena", {
        declared.key: DistributionSet(declared.key, ResolutionStatus.COMPLETE, tuple(distributions[:2])),
    }, objects)
    storage = MemoryStorage()
    materializer = MemoryMaterializer(storage)
    transfer = MemoryTransfer(objects)
    planner = ResolutionPlanner(
        MemoryProviders(provider), storage, materializer=materializer, staging_root=staging,
    )
    tx = FileProjectTransaction()
    executor = SyncExecutor(planner, transfer, pending=PendingController(tx), transactions=tx, load_project=tx.view)
    request = PlanRequest(PlanOperation.SYNC, project=tx.view(files))
    approved_plan = planner.plan(request)
    assert approved_plan.totals.new_download_bytes == 20
    permitted = StrictApproval().issue(approved_plan, limits=ApprovalLimits(30))

    provider.distributions[declared.key] = DistributionSet(
        declared.key, ResolutionStatus.COMPLETE, tuple(distributions[index] for index in catalogue_indices),
    )
    updated = planner.plan(request)
    assert updated.totals.logical_inputs == len(catalogue_indices)
    assert updated.totals.new_download_bytes == 10 * len(catalogue_indices)
    assert updated.semantics.id != approved_plan.semantics.id
    result = executor.execute(approved_plan, approval=permitted)
    assert ErrorCode.APPROVAL_MISMATCH in _codes(result)
    assert ErrorCode.BUDGET_EXCEEDED not in _codes(result)
    assert not transfer.calls and not materializer.materialize_calls and not tx.commits
    assert not (root / files.pending).exists() and not (root / files.snapshot).exists()
    assert not (root / "reads").exists() and (root / files.intent).read_bytes() == before


def test_at51_stops_before_placing_a_body_that_exceeds_the_approved_limit(frozen_restore):
    request, planner, executor, provider, transfer, materializer = frozen_restore
    a = request.snapshot.inputs[0]
    request = replace(request, scope=InputScope(False, (Selector(SelectorKind.LOGICAL_INPUT, a.id),)))
    plan = planner.plan(request)
    approved = StrictApproval().issue(plan, limits=ApprovalLimits(plan.totals.new_download_bytes))
    provider.objects[a.sources[0]] += b"excess"
    assert provider.objects is transfer.objects
    result = executor.execute(plan, approval=approved)
    assert ErrorCode.BUDGET_EXCEEDED in _codes(result)
    assert result.received_bytes == len(provider.objects[a.sources[0]]) > a.content.size
    assert transfer.calls
    assert not materializer.materialize_calls and not request.target.exists()
