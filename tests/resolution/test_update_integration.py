"""Integrate Intent edits, Content revision, and Workspace repair with Pending."""

from dataclasses import replace

import pytest

from mona.contracts.common import (
    CompletenessStatus,
    ExecutionPolicy,
    InputScope,
    ProjectFiles,
    Selector,
    SelectorKind,
)
from mona.contracts.diagnostics import Diagnostic, ErrorCode
from mona.contracts.resolution import (
    ChangeKind,
    ContentTransition,
    PlanOperation,
    PlanRequest,
)
from mona.contracts.sources import (
    Distribution,
    DistributionEvidence,
    DistributionSet,
    ResolutionStatus,
)
from mona.contracts.storage import (
    MaterializationResult,
    PlacementAction,
    TransferResult,
    TransferStatus,
)
from mona.core.canonical import atomic_write
from mona.core.intent import Intent, IntentSelection, Request, write_intent
from mona.core.models import Content, LogicalInput, Source
from mona.core.snapshot import RequestResolution, Snapshot, write_snapshot
from mona.core.state import (
    Availability,
    Ownership,
    PlacementMethod,
    Verification,
    WorkspaceEntry,
    WorkspaceState,
)
from mona.resolution.execution import SyncExecutor
from mona.resolution.pending import PendingController
from mona.resolution.planning import ResolutionPlanner

from .doubles import (
    MemoryMaterializer,
    MemoryProvider,
    MemoryProviders,
    MemoryStorage,
    MemoryTransfer,
)
from .transactions import FileProjectTransaction


def _write_base(root, *keys):
    files = ProjectFiles(root)
    intent = Intent(tuple(Request(key, "url", url=f"https://public.example/{key}", output=key) for key in keys))
    snapshot = Snapshot(
        tuple(LogicalInput(
            request.key, request.output, (Source("url", url=request.url),), Content.from_bytes(request.key.encode()),
        ) for request in intent.requests),
        tuple(RequestResolution(req.key, req.fingerprint, (req.key,)) for req in intent.requests),
        intent.fingerprint,
    )
    write_intent(root / files.intent, intent)
    write_snapshot(root / files.snapshot, snapshot)
    return files, intent, snapshot


def _services(files, objects, *, materializer_class=MemoryMaterializer, transfer_class=MemoryTransfer):
    sources = {key: Source("url", url=url) for key, (url, _) in objects.items()}
    bodies = {sources[key]: body for key, (_, body) in objects.items()}
    provider = MemoryProvider("url", {
        key: DistributionSet(key, ResolutionStatus.COMPLETE, (
            Distribution(source, DistributionEvidence(size=len(bodies[source]))),
        )) for key, source in sources.items()
    }, bodies)
    storage = MemoryStorage()
    tx = FileProjectTransaction()
    planner = ResolutionPlanner(
        MemoryProviders(provider), storage, materializer=materializer_class(storage), staging_root=files.root,
    )
    transfer = transfer_class(bodies)
    sync = SyncExecutor(planner, transfer, pending=PendingController(tx), transactions=tx)
    return tx, storage, provider, transfer, planner, sync


def _selection(name):
    return InputScope(False, (Selector(SelectorKind.SELECTION, name),))


@pytest.mark.parametrize("operation", [PlanOperation.SYNC, PlanOperation.UPDATE])
def test_partial_operation_after_intent_edit_preserves_old_snapshot_until_every_new_input_is_pinned(
    tmp_path, operation,
):
    files, original_intent, base = _write_base(tmp_path, "alpha")
    original = (tmp_path / files.snapshot).read_bytes()
    objects = {key: (f"https://public.example/{key}", key.encode()) for key in ("beta", "gamma")}
    intent = original_intent
    for key, (url, _) in objects.items():
        intent = intent.with_request(Request(key, "url", url=url, output=key))
        intent = intent.with_selection(IntentSelection(key, (f"request:{key}",)))
    write_intent(tmp_path / files.intent, intent, overwrite=True)
    catalogue = {**objects, "alpha": (original_intent.requests[0].url, b"alpha")}
    tx, _, provider, transfer, planner, sync = _services(files, catalogue)
    policy = ExecutionPolicy(allow_content_change=operation is PlanOperation.UPDATE)
    plan = planner.plan(PlanRequest(operation, policy, project=tx.view(files), scope=_selection("beta")))
    assert plan.totals.blockers == 0, plan.diagnostics
    assert set(plan.assessment.adopted.unpinned) == {
        item.id for item in plan.assessment.adopted.inputs if item.path in {"beta", "gamma"}
    }
    first = sync.execute(plan)
    assert first.completeness.snapshot is CompletenessStatus.INCOMPLETE
    assert first.project.snapshot == base
    assert first.project.pending is not None
    pending = first.project.pending
    assert pending.base_snapshot_id == base.snapshot_id
    assert {item.path for item in pending.inputs if item.content is None} == {"gamma"}
    if operation is PlanOperation.SYNC:
        assert "alpha" not in provider.resolve_calls
    assert transfer.calls[0].source.url == objects["beta"][0]
    assert (tmp_path / files.snapshot).read_bytes() == original
    assert (tmp_path / "beta").read_bytes() == b"beta"
    assert not (tmp_path / "alpha").exists() and not (tmp_path / "gamma").exists()

    phase_one_membership = pending.requests
    resolved = list(provider.resolve_calls)
    second = sync.run(PlanRequest(PlanOperation.SYNC, project=tx.view(files), scope=_selection("gamma")))
    assert second.project.snapshot is not None, second.diagnostics
    assert second.project.snapshot.requests == phase_one_membership
    assert next(item for item in second.project.snapshot.inputs if item.id == "alpha") == base.inputs[0]
    assert second.project.snapshot.snapshot_id != base.snapshot_id
    assert second.project.pending is None
    assert provider.resolve_calls == resolved
    assert [row.source.url for row in transfer.calls] == [objects[key][0] for key in ("beta", "gamma")]
    assert (tmp_path / "gamma").read_bytes() == b"gamma"


class _InterruptedRevisionTransfer(MemoryTransfer):
    def __init__(self, bodies):
        super().__init__(bodies)
        self.interrupted = False

    def acquire(self, requests, *, policy, budget):
        output = []
        for request in requests:
            if request.source.url.endswith("/beta") and not self.interrupted:
                self.interrupted = True
                self.calls.append(request)
                output.append(TransferResult(
                    request.key, request.source, TransferStatus.INTERRUPTED, 0,
                    diagnostics=(Diagnostic(ErrorCode.TRANSFER_INTERRUPTED, "Injected revision interruption"),),
                ))
            else:
                output.extend(super().acquire((request,), policy=policy, budget=budget))
        return tuple(output)


def test_content_revision_requires_explicit_update_and_resumes_without_replacing_previous_pins_early(tmp_path):
    files, prior, base = _write_base(tmp_path, "alpha", "beta")
    original = (tmp_path / files.snapshot).read_bytes()
    objects = {key: (f"https://new.example/{key}", f"replacement {key}".encode()) for key in ("alpha", "beta")}
    edited = Intent(tuple(replace(req, url=objects[req.key][0]) for req in prior.requests))
    write_intent(tmp_path / files.intent, edited, overwrite=True)
    tx, storage, provider, transfer, planner, sync = _services(
        files, objects, transfer_class=_InterruptedRevisionTransfer,
    )
    for item in base.inputs:
        storage.add(tmp_path / "cache" / item.id, item.id.encode())
    view = tx.view(files)
    for operation, allowed in ((PlanOperation.SYNC, False), (PlanOperation.SYNC, True), (PlanOperation.UPDATE, False)):
        plan = planner.plan(PlanRequest(operation, ExecutionPolicy(allow_content_change=allowed), project=view))
        assert any(note.code is ErrorCode.CONTENT_CHANGE_REQUIRES_APPROVAL for note in plan.diagnostics)
        sync.execute(plan)
        assert not transfer.calls
        assert tx.revision(files) == view.revision

    allowed = PlanRequest(PlanOperation.UPDATE, ExecutionPolicy(allow_content_change=True), project=view)
    plan = planner.plan(allowed)
    assert {item.transition for item in plan.semantics.inputs} == {ContentTransition.REVISE}
    assert all(item.before is not None and item.expected is None for item in plan.semantics.inputs)
    attempted = sync.execute(plan)
    assert attempted.completeness.snapshot is CompletenessStatus.INCOMPLETE
    suspended = tx.view(files)
    assert suspended.snapshot == base
    assert suspended.pending.unpinned == ("beta",)
    assert (tmp_path / files.snapshot).read_bytes() == original
    assert (tmp_path / "alpha").read_bytes() == objects["alpha"][1]
    assert not (tmp_path / "beta").exists()

    prior_resolution = list(provider.resolve_calls)
    finished = sync.run(PlanRequest(PlanOperation.SYNC, project=suspended))
    assert finished.project.pending is None
    assert finished.project.snapshot.dataset_id != base.dataset_id
    assert finished.project.snapshot.snapshot_id != base.snapshot_id
    assert {item.id: item.content for item in finished.project.snapshot.inputs} == {
        key: Content.from_bytes(body) for key, (_, body) in objects.items()
    }
    assert provider.resolve_calls == prior_resolution
    assert len(transfer.calls) == 3
    assert transfer.calls[-1].source.url == objects["beta"][0]


@pytest.mark.parametrize("select_new", [True, False], ids=["include-new", "exclude-fixed"])
def test_update_scoped_to_new_run_does_not_unpin_existing_runs(tmp_path, select_new):
    files = ProjectFiles(tmp_path)
    declared = Request("reads", "geo", accession="GSE1", distribution="ena_fastq")
    intent = Intent((declared,))
    distribution, objects = [], {}
    for index in range(1, 4):
        run = f"ERR{index}"
        member = f"{run}.fastq.gz"
        source = Source("ena", run, "ena_fastq", member, metadata={"geo_series": "GSE1", "run": run})
        body = run.encode()
        objects[source] = body
        distribution.append(Distribution(source, DistributionEvidence(size=len(body)), suggested_path=member))
    existing = tuple(LogicalInput(
        row.source.accession, row.suggested_path, (row.source,), Content.from_bytes(objects[row.source]),
    ) for row in distribution[:2])
    base = Snapshot(
        existing, (RequestResolution(declared.key, declared.fingerprint, tuple(item.id for item in existing)),),
        intent.fingerprint,
    )
    write_intent(tmp_path / files.intent, intent)
    write_snapshot(tmp_path / files.snapshot, base)
    catalogue = {"reads": DistributionSet("reads", ResolutionStatus.COMPLETE, tuple(distribution))}
    storage = MemoryStorage()
    geo = MemoryProvider("geo", catalogue, objects)
    planner = ResolutionPlanner(
        MemoryProviders(geo, MemoryProvider("ena", {}, objects)), storage,
        materializer=MemoryMaterializer(storage), staging_root=tmp_path,
    )
    tx = FileProjectTransaction()
    transfer = MemoryTransfer(objects)
    sync = SyncExecutor(planner, transfer, pending=PendingController(tx), transactions=tx)
    scope = (
        InputScope(False, (Selector(SelectorKind.RUN, "ERR3"),)) if select_new
        else InputScope(exclude=tuple(Selector(SelectorKind.RUN, run) for run in ("ERR1", "ERR2")))
    )
    request = PlanRequest(
        PlanOperation.UPDATE, ExecutionPolicy(allow_content_change=True), scope=scope, project=tx.view(files),
    )
    plan = planner.plan(request)
    assert plan.totals.blockers == 0, plan.diagnostics
    retained = {item.sources[0].accession: item for item in plan.assessment.adopted.inputs}
    assert retained["ERR1"] == existing[0]
    assert retained["ERR2"] == existing[1]
    assert retained["ERR3"].content is None
    result = sync.execute(plan)
    assert result.project.pending is None, result.diagnostics
    assert {item.sources[0].accession for item in result.project.snapshot.inputs} == {"ERR1", "ERR2", "ERR3"}
    assert [row.source.accession for row in transfer.calls] == ["ERR3"]


def test_offline_update_of_known_local_input_does_not_resolve_unselected_archive(tmp_path):
    files = ProjectFiles(tmp_path)
    archive = Request("reads", "geo", accession="GSE1", distribution="ena_fastq")
    local = Request("local-only", "local", path="raw-local", output="prepared-local")
    intent = Intent((archive, local))
    archive_source = Source(
        "ena", "ERR1", "ena_fastq", "ERR1.fastq.gz", metadata={"geo_series": "GSE1", "run": "ERR1"},
    )
    archived_input = LogicalInput("archive", "ERR1.fastq.gz", (archive_source,), Content.from_bytes(b"archive"))
    local_input = LogicalInput("local", "prepared-local", (Source("local"),), Content.from_bytes(b"old version"))
    snapshot = Snapshot((archived_input, local_input), (
        RequestResolution(archive.key, archive.fingerprint, (archived_input.id,)),
        RequestResolution(local.key, local.fingerprint, (local_input.id,)),
    ), intent.fingerprint)
    replacement = b"current local data"
    (tmp_path / "raw-local").write_bytes(replacement)
    write_intent(tmp_path / files.intent, intent)
    write_snapshot(tmp_path / files.snapshot, snapshot)
    storage = MemoryStorage()
    tx = FileProjectTransaction()
    planner = ResolutionPlanner(MemoryProviders(), storage, materializer=MemoryMaterializer(storage))
    transfer = MemoryTransfer({})
    sync = SyncExecutor(planner, transfer, pending=PendingController(tx), transactions=tx)
    plan = planner.plan(PlanRequest(
        PlanOperation.UPDATE, ExecutionPolicy(offline=True, allow_content_change=True),
        InputScope(False, (Selector(SelectorKind.LOGICAL_INPUT, local_input.id),)), tx.view(files),
    ))
    assert plan.totals.blockers == 0, plan.diagnostics
    result = sync.execute(plan)
    assert result.project.pending is None, result.diagnostics
    assert result.project.snapshot.dataset_id != snapshot.dataset_id
    assert archived_input in result.project.snapshot.inputs
    assert replace(local_input, content=Content.from_bytes(replacement)) in result.project.snapshot.inputs
    assert (tmp_path / "prepared-local").read_bytes() == replacement
    assert not (tmp_path / archived_input.path).exists()
    assert not transfer.calls


def test_intent_source_edit_with_undetermined_bytes_never_adopts_from_previous_cache(tmp_path):
    files, base_intent, base = _write_base(tmp_path, "example")
    source = "https://other.example/example"
    edited = base_intent.with_request(replace(base_intent.requests[0], url=source))
    write_intent(tmp_path / files.intent, edited, overwrite=True)
    tx, storage, _, transfer, planner, sync = _services(files, {"example": (source, b"replace")})
    storage.add(tmp_path / "cache" / "example", b"example")
    initial = tx.view(files)
    ambiguous = planner.plan(PlanRequest(PlanOperation.SYNC, project=initial))
    assert any(note.code is ErrorCode.SOURCE_AMBIGUOUS for note in ambiguous.diagnostics)
    assert any(change.kind in {ChangeKind.UNRESOLVABLE, ChangeKind.SOURCE_CHANGED}
               for changeset in ambiguous.changes for change in changeset.changes)
    sync.execute(ambiguous)
    assert not transfer.calls
    assert tx.revision(files) == initial.revision
    assert tx.view(files).snapshot == base and tx.view(files).pending is None


class _RepairMaterializer(MemoryMaterializer):
    def plan(self, request, *, policy):
        plan = super().plan(request, policy=policy)
        return replace(plan, placements=tuple(
            replace(row, action=PlacementAction.REPAIR, method=PlacementMethod.COPY, additional_bytes=row.content.size)
            if row.path == "damaged" and row.action is PlacementAction.CONFLICT else row for row in plan.placements
        ))

    def materialize(self, plan, *, policy, constraints):
        repaired, rest = [], []
        for row in plan.placements:
            if row.action is PlacementAction.REPAIR:
                assert row.path == "damaged"
                destination = plan.request.target / row.path
                assert constraints.permits(destination)
                assert self.storage.verify(row.location, expected=row.content).verification is Verification.VERIFIED
                atomic_write(destination, row.location.path.read_bytes(), overwrite=True)
                repaired.append(replace(row, action=PlacementAction.KEEP, method=PlacementMethod.EXISTING))
            else:
                rest.append(row)
        outcome = super().materialize(replace(plan, placements=tuple(rest)), policy=policy, constraints=constraints)
        return MaterializationResult((*repaired, *outcome.placements), outcome.complete)


def test_workspace_repair_restores_pinned_bytes_without_intent_or_snapshot_writes(tmp_path):
    files, _, base = _write_base(tmp_path, "damaged", "missing")
    (files.root / "damaged").write_bytes(b"preexisting wrong bytes")
    tx, storage, provider, transfer, planner, sync = _services(files, {}, materializer_class=_RepairMaterializer)
    for item in base.inputs:
        storage.add(tmp_path / "cache" / item.id, item.id.encode())
    workspace = WorkspaceState(base.snapshot_id, (
        WorkspaceEntry("damaged", "damaged", Availability.AVAILABLE, Verification.MISMATCH, Ownership.MONA),
        WorkspaceEntry("missing", "missing", Availability.MISSING, Verification.NOT_CHECKED),
    ))
    view = tx.view(files, workspace=workspace)
    plan = planner.plan(PlanRequest(PlanOperation.RESTORE, project=view))
    assert plan.totals.blockers == 0
    assert {change.kind for changes in plan.changes for change in changes.changes} >= {
        ChangeKind.WORKSPACE_MISMATCH, ChangeKind.NOT_MATERIALIZED,
    }
    assert plan.totals.new_download_bytes == 0
    result = sync.execute(plan)
    assert result.materialization is not None, result.diagnostics
    assert result.materialization.complete
    assert result.project.snapshot == base
    assert tx.revision(files) == view.revision and tx.commits == []
    assert not transfer.calls and not provider.resolve_calls
    for item in base.inputs:
        assert Content.from_bytes((tmp_path / item.path).read_bytes()) == item.content
