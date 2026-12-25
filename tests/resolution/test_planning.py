"""Acceptance tests for read-only planning and strict approval."""

from dataclasses import replace

import pytest

from mona.contracts.common import (
    ExecutionPolicy,
    InputScope,
    ProjectFiles,
    Selector,
    SelectorKind,
)
from mona.contracts.diagnostics import ErrorCode, OperationError
from mona.contracts.resolution import (
    ApprovalLimits,
    ApprovedPlan,
    PlanOperation,
    PlanRequest,
)
from mona.contracts.sources import (
    ChecksumEvidence,
    Distribution,
    DistributionEvidence,
    DistributionSet,
    EvidenceBasis,
    ResolutionStatus,
)
from mona.contracts.storage import LookupStatus, PlacementMode, StorageTier
from mona.core.intent import Intent, Request, write_intent
from mona.core.models import LogicalInput, Source
from mona.core.snapshot import RequestResolution, Snapshot
from mona.core.state import PlacementMethod
from mona.resolution.execution import SyncExecutor
from mona.resolution.pending import PendingController
from mona.resolution.planning import (
    Acquisition,
    ResolutionPlanner,
    ResolutionPlanRequest,
    StrictApproval,
)

from .doubles import (
    MemoryMaterializer,
    MemoryProvider,
    MemoryProviders,
    MemoryStorage,
    MemoryTransfer,
    bytes_content,
)
from .transactions import FileProjectTransaction


def snapshot_for(items):
    intent = Intent(tuple(Request(item.id, "url", url=item.sources[0].url) for item in items))
    records = tuple(RequestResolution(item.key, item.fingerprint, (item.key,)) for item in intent.requests)
    return Snapshot(tuple(items), records, intent.fingerprint)


def source_for(key):
    return Source("url", url=f"https://archive.example/{key}")


def services(tmp_path, storage, provider, *, pending=None):
    materializer = MemoryMaterializer(storage)
    planner = ResolutionPlanner(MemoryProviders(provider), storage, materializer=materializer, staging_root=tmp_path)
    transfer = MemoryTransfer(provider.objects)
    return planner, SyncExecutor(planner, transfer, pending=pending), transfer, materializer


@pytest.fixture
def mixed(tmp_path):
    storage = MemoryStorage()
    root = tmp_path / "workspace"
    sizes = dict(zip("ABCDEFG", (100, 200, 300, 400, 500, 600, 500), strict=True))
    data = {key: (b"E" if key == "G" else key.encode()) * size for key, size in sizes.items()}
    locations = {
        "A": (root / "a.txt", StorageTier.WORKSPACE),
        "B": (tmp_path / "cache" / "b", StorageTier.PRIVATE_CACHE),
        "C": (tmp_path / "pool" / "c", StorageTier.SHARED_POOL),
        "F": (tmp_path / "cache" / "f", StorageTier.PRIVATE_CACHE),
    }
    for key, (path, tier) in locations.items():
        storage.add(path, data[key], tier)
    provider = MemoryProvider("url", {}, {source_for(key): body for key, body in data.items()})
    items = [LogicalInput(key, f"{key.lower()}.txt", (source_for(key),), bytes_content(body))
             for key, body in data.items()]
    planner, sync, transfer, materializer = services(tmp_path, storage, provider)
    request = PlanRequest(PlanOperation.RESTORE, snapshot=snapshot_for(items), target=root)
    return planner, sync, transfer, materializer, storage, provider, request, locations, data


def test_at15_exact_aggregate_and_transfer(mixed):
    planner, sync, transfer, materializer, storage, provider, request, _, data = mixed
    planned = planner.plan(request)
    assert planned == planner.plan(request)
    totals = planned.totals
    assert (totals.logical_inputs, totals.unique_contents) == (7, 6)
    assert (totals.total_logical_bytes, totals.total_unique_bytes) == (2600, 2100)
    assert (totals.materialized_bytes, totals.reusable_bytes, totals.conditional_reuse_bytes) == (100, 1100, 0)
    assert (planned.assessment.materialized_contents, planned.assessment.reusable_contents) == (1, 3)
    assert (totals.new_download_contents, totals.new_download_bytes) == (2, 900)
    assert (totals.additional_storage_bytes, totals.temporary_bytes) == (2500, 1500)
    assert not storage.verify_calls and not transfer.calls and not provider.resolve_calls
    assert not materializer.materialize_calls
    assert [path.name for path in request.target.iterdir()] == ["a.txt"]
    result = sync.execute(planned)
    assert result.materialization.complete and result.received_bytes == 900
    assert len(transfer.calls) == 2 and {item.expected.size for item in transfer.calls} == {400, 500}
    assert all((request.target / f"{key.lower()}.txt").read_bytes() == body for key, body in data.items())


@pytest.mark.parametrize("cap,success", [(899, False), (900, True)])
def test_at16_preflight_rejects_budget_shortfall(mixed, cap, success):
    _, sync, transfer, _, _, provider, request, _, _ = mixed
    result = sync.run(replace(request, policy=ExecutionPolicy(max_download_bytes=cap)))
    if success:
        assert result.materialization.complete and result.received_bytes == 900
    else:
        assert ErrorCode.BUDGET_EXCEEDED in {item.code for item in result.diagnostics}
        assert not provider.locate_calls and not transfer.calls and result.received_bytes == 0


def test_at17_cache_eviction_cannot_increase_the_approved_transfer(mixed):
    planner, sync, transfer, materializer, _, _, request, locations, _ = mixed
    planned = planner.plan(request)
    approval = StrictApproval().issue(planned, limits=ApprovalLimits(900))
    locations["B"][0].unlink()
    fresh = planner.plan(request)
    assert fresh.semantics.id == planned.semantics.id and fresh.totals.new_download_bytes == 1100
    result = sync.execute(planned, approval=approval)
    assert ErrorCode.BUDGET_EXCEEDED in {item.code for item in result.diagnostics}
    assert not transfer.calls and not materializer.materialize_calls and result.received_bytes == 0


def test_at51_new_cache_reduces_transfer_without_reapproval(mixed):
    planner, sync, transfer, _, storage, _, request, locations, data = mixed
    planned = planner.plan(request)
    approval = StrictApproval().issue(planned, limits=ApprovalLimits(900, 2500, 1500))
    storage.add(locations["B"][0].with_name("d"), data["D"])
    fresh = planner.plan(request)
    assert fresh.semantics.id == planned.semantics.id and fresh.totals.new_download_bytes == 500
    result = sync.execute(planned, approval=approval)
    assert result.materialization.complete and result.received_bytes == 500 and len(transfer.calls) == 1


def only(*keys):
    return InputScope(False, tuple(Selector(SelectorKind.LOGICAL_INPUT, key) for key in keys))


@pytest.mark.parametrize("change", ["add", "swap", "target", "relative_path", "mode", "method", "rebind"])
def test_at51_rejects_new_targets_members_or_execution_options(mixed, change):
    planner, sync, transfer, _, _, _, request, _, _ = mixed
    first = ResolutionPlanRequest(request.operation, snapshot=request.snapshot, target=request.target, scope=only("D"))
    approval = StrictApproval().issue(planner.plan(first), limits=ApprovalLimits(900))
    if change == "target":
        changed = replace(first, target=request.target.with_name("alternate"))
    elif change == "relative_path":
        entries = tuple(replace(item, path="changed.dat") if item.id == "D" else item
                        for item in request.snapshot.inputs)
        changed = replace(first, snapshot=replace(request.snapshot, inputs=entries))
    elif change == "mode":
        changed = replace(first, placement_mode=PlacementMode.STRICT)
    elif change == "method":
        changed = replace(first, requested_method=PlacementMethod.REFLINK)
    elif change == "rebind":
        changed = replace(first, rebind_ids=("D",))
    else:
        changed = replace(first, scope=only("D", "E") if change == "add" else only("E"))
    result = sync.execute(planner.plan(changed), approval=approval)
    assert ErrorCode.APPROVAL_MISMATCH in {item.code for item in result.diagnostics}
    assert not transfer.calls


def test_plain_approval_cannot_strip_mode_restriction(mixed):
    planner, _, _, _, _, _, request, _, _ = mixed
    strict = planner.plan(ResolutionPlanRequest(
        request.operation, snapshot=request.snapshot, target=request.target, placement_mode=PlacementMode.STRICT,
    ))
    service = StrictApproval()
    issued = service.issue(strict, limits=ApprovalLimits(900))
    stripped = ApprovedPlan(issued.semantics_id, issued.limits)
    assert service.validate(issued, current=strict).allowed
    assert not service.validate(stripped, current=strict).allowed


@pytest.mark.parametrize("historical", [False, True])
def test_at49_warm_and_cold_stores_pin_same_current_mutable_url(tmp_path, historical):
    old, latest = b"old!", b"new!"
    source = source_for("changing")
    checksum = ChecksumEvidence("sha256", bytes_content(old).sha256, EvidenceBasis.HISTORICAL_RECORD)
    distribution = Distribution(
        source, DistributionEvidence(size=len(latest), checksums=(checksum,) if historical else ()),
        suggested_path="input.dat",
    )
    provider = MemoryProvider("url", {"r": DistributionSet("r", ResolutionStatus.COMPLETE, (distribution,))},
                              {source: latest})
    pins, plans = [], []
    for warm in (False, True):
        root = tmp_path / str(warm)
        root.mkdir()
        files = ProjectFiles(root)
        write_intent(root / files.intent, Intent((Request("r", "url", url=source.url),)))
        tx = FileProjectTransaction()
        storage = MemoryStorage()
        if warm:
            storage.add(tmp_path / "historical", old)
        planner, sync, transfer, _ = services(tmp_path, storage, provider, pending=PendingController(tx))
        plan = planner.plan(PlanRequest(PlanOperation.SYNC, project=tx.view(files)))
        plans.append(plan)
        assert plan.assessment.inputs[0].action is Acquisition.DOWNLOAD
        assert plan.resolved.concrete.inputs[0].content is None and not storage.find_calls
        result = sync.execute(plan)
        assert len(transfer.calls) == 1 and result.project.pending is None
        pins.append(result.project.snapshot.inputs[0].content)
        assert (root / "input.dat").read_bytes() == latest
    assert plans[0].resolved.concrete == plans[1].resolved.concrete
    assert pins == [bytes_content(latest)] * 2
    fixed = snapshot_for((LogicalInput("old", "old.dat", (source,), bytes_content(old)),))
    for warm in (False, True):
        storage = MemoryStorage()
        if warm:
            storage.add(tmp_path / "old-store", old)
        _, sync, _, _ = services(tmp_path, storage, provider)
        result = sync.run(PlanRequest(PlanOperation.RESTORE, snapshot=fixed, target=tmp_path / f"restore-{warm}"))
        assert fixed.inputs[0].content == bytes_content(old)
        if warm:
            assert result.materialization.complete and (tmp_path / "restore-True" / "old.dat").read_bytes() == old
        else:
            assert result.materialization is None and result.diagnostics


def test_unknown_transfer_size_is_not_zero(tmp_path):
    source = source_for("unknown")
    provider = MemoryProvider("url", {"r": DistributionSet("r", ResolutionStatus.COMPLETE, (Distribution(source),))},
                              {source: b"unknown"})
    tx = FileProjectTransaction()
    write_intent(tmp_path / "mona.toml", Intent((Request("r", "url", url=source.url),)))
    planner, sync, transfer, _ = services(tmp_path, MemoryStorage(), provider, pending=PendingController(tx))
    request = PlanRequest(PlanOperation.SYNC, project=tx.view(ProjectFiles(tmp_path)))
    plan = planner.plan(request)
    assert plan.totals.unknown_size_inputs == 1
    assert plan.totals.new_download_bytes is None and plan.totals.total_logical_bytes is None
    with pytest.raises(OperationError) as failure:
        StrictApproval().issue(plan, limits=ApprovalLimits(100))
    assert failure.value.diagnostic.code is ErrorCode.UNKNOWN_SIZE
    result = sync.run(replace(request, policy=ExecutionPolicy(max_download_bytes=100)))
    assert ErrorCode.UNKNOWN_SIZE in {item.code for item in result.diagnostics}
    assert not transfer.calls


def test_offline_conditional_reuse_verifies_bytes_without_network(tmp_path):
    item = LogicalInput("a", "a", (source_for("a"),), bytes_content(b"fixed"))
    storage = MemoryStorage()
    storage.add(tmp_path / "cache-entry", b"fixed", status=LookupStatus.NEEDS_VERIFICATION)
    provider = MemoryProvider("url", {}, {})
    planner, sync, transfer, _ = services(tmp_path, storage, provider)
    request = PlanRequest(PlanOperation.RESTORE, policy=ExecutionPolicy(offline=True),
                          snapshot=snapshot_for((item,)), target=tmp_path / "target")
    plan = planner.plan(request)
    assert plan.totals.conditional_reuse_bytes == 5 and not plan.totals.blockers
    assert not storage.verify_calls
    result = sync.execute(plan)
    assert result.materialization.complete and storage.verify_calls
    assert not transfer.calls and not provider.locate_calls and not provider.resolve_calls
