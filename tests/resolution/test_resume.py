from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from shutil import copyfile

import pytest

from mona.contracts.common import (
    CompletenessStatus,
    ExecutionPolicy,
    InputScope,
    ProjectFiles,
    Selector,
    SelectorKind,
)
from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError, Severity
from mona.contracts.resolution import PlanOperation, PlanRequest
from mona.contracts.sources import (
    Distribution,
    DistributionEvidence,
    DistributionSet,
    ReadRelation,
    ReadRole,
    ResolutionStatus,
)
from mona.contracts.storage import CacheStats, TransferResult, TransferStatus
from mona.core.intent import Intent, Request, write_intent
from mona.core.models import Content, Source
from mona.core.snapshot import read_snapshot, write_snapshot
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


def _catalogue(count):
    members = []
    bodies = {}
    for i in range(1, count + 1):
        run = f"ERR{i}"
        member = f"{run}.fastq.gz"
        source = Source("ena", run, "ena_fastq", member, metadata={"geo_series": "GSE1", "run": run})
        body = f"file for {run}\n".encode()
        members.append(Distribution(
            source,
            DistributionEvidence(size=len(body), immutable_version=True, current_version_confirmed=True),
            suggested_path=f"reads/{member}", reads=ReadRelation(geo_series="GSE1", run=run, role=ReadRole.SINGLE),
        ))
        bodies[source] = body
    return DistributionSet("reads", ResolutionStatus.COMPLETE, tuple(members)), bodies


class _RecordingTransfer(MemoryTransfer):
    def __init__(self, objects):
        super().__init__(objects)
        self.sources = []

    def acquire(self, requests, *, policy, budget):
        requests = tuple(requests)
        self.sources.extend(request.source for request in requests)
        return super().acquire(requests, policy=policy, budget=budget)


def _environment(root, staging, count, *, transfer_class=_RecordingTransfer,
                 materializer_class=MemoryMaterializer, cache_class=None):
    root.mkdir(exist_ok=True)
    staging.mkdir()
    files = ProjectFiles(root)
    distributions, bodies = _catalogue(count)
    datasets = {"reads": distributions, "GSE1": distributions}
    geo = MemoryProvider("geo", datasets, bodies)
    ena = MemoryProvider("ena", datasets, bodies)
    storage = MemoryStorage()
    cache_root = root.parent / "cache" if cache_class is not None else None
    cache = cache_class(cache_root, storage) if cache_class is not None else None
    planner = ResolutionPlanner(
        MemoryProviders(geo, ena), storage, materializer=materializer_class(storage), staging_root=staging,
        cache_root=cache_root,
    )
    transactions = FileProjectTransaction()
    pending = PendingController(transactions)
    transfer = transfer_class(bodies)
    executor = SyncExecutor(planner, transfer, pending=pending, transactions=transactions, cache=cache)
    return files, transactions, pending, geo, planner, transfer, executor


def test_at24_at47_at48_sync_resumes_original_membership_from_only_shared_files(tmp_path):
    files, tx, controller, provider, planner, transfer, executor = _environment(
        tmp_path / "original", tmp_path / "staging-original", 100,
    )
    intent = Intent((Request("reads", "geo", accession="GSE1", distribution="ena_fastq"),))
    write_intent(files.root / files.intent, intent)
    trial_scope = InputScope(False, tuple(Selector(SelectorKind.RUN, f"ERR{i}") for i in (1, 2)))
    first_plan = planner.plan(PlanRequest(PlanOperation.SYNC, scope=trial_scope, project=tx.view(files)))
    assert first_plan.completeness.selection is CompletenessStatus.COMPLETE
    assert first_plan.completeness.snapshot is CompletenessStatus.INCOMPLETE
    assert first_plan.totals.logical_inputs == 2
    assert len(first_plan.assessment.adopted.inputs) == 100
    assert not (files.root / files.pending).exists()

    first = executor.execute(first_plan)
    assert first.project is not None, first.diagnostics
    assert first.completeness.snapshot is CompletenessStatus.INCOMPLETE
    assert first.project.snapshot is None
    assert {source.accession for source in transfer.sources} == {"ERR1", "ERR2"}
    assert len(transfer.sources) == 2
    assert len(provider.resolve_calls) >= 1
    assert len(first.project.pending.inputs) == 100
    assert len(first.project.pending.unpinned) == 98
    assert len(tuple((files.root / "reads").glob("*"))) == 2

    trial = controller.partial_snapshot(first.project, trial_scope)
    trial_path = files.root / "trial.mona.json"
    write_snapshot(trial_path, trial)
    assert read_snapshot(trial_path) == trial
    assert {item.sources[0].accession for item in trial.inputs} == {"ERR1", "ERR2"}

    destination, receiving_tx, _, upstream, next_planner, next_transfer, next_executor = _environment(
        tmp_path / "other-machine", tmp_path / "staging-other", 110,
    )
    copyfile(files.root / files.intent, destination.root / destination.intent)
    with pytest.raises(OperationError) as exc:
        receiving_tx.view(destination)
    assert exc.value.diagnostic.code is ErrorCode.PENDING_MISSING
    assert upstream.resolve_calls == [] and next_transfer.sources == []
    copyfile(files.root / files.pending, destination.root / destination.pending)
    assert {path.name for path in destination.root.iterdir()} == {destination.intent, destination.pending}
    received = receiving_tx.view(destination)
    assert received.pending == first.project.pending
    assert received.workspace is None
    assert len(upstream.distributions["reads"].distributions) == 110

    resume_scope = InputScope(False, tuple(
        Selector(SelectorKind.LOGICAL_INPUT, input_id) for input_id in received.pending.unpinned
    ))
    resumed_plan = next_planner.plan(PlanRequest(PlanOperation.SYNC, scope=resume_scope, project=received))
    assert resumed_plan.totals.logical_inputs == 98
    assert resumed_plan.assessment.adopted is None
    assert resumed_plan.semantics.pending_id == received.pending.pending_id
    assert resumed_plan.semantics.pending_record_id == received.pending.record_id

    final = next_executor.execute(resumed_plan)
    assert final.project is not None, final.diagnostics
    assert final.completeness.snapshot is CompletenessStatus.COMPLETE
    assert final.project.pending is None
    assert final.project.intent.pending_id is None
    assert final.project.intent.pending_record_id is None
    assert len(upstream.resolve_calls) == 0
    assert len(next_transfer.sources) == 98
    assert {source.accession for source in next_transfer.sources} == {f"ERR{i}" for i in range(3, 101)}
    restored = read_snapshot(destination.root / destination.snapshot)
    assert restored == final.project.snapshot
    assert len(restored.inputs) == 100
    assert all(item.content is not None for item in restored.inputs)
    assert {item.sources[0].accession for item in restored.inputs} == {f"ERR{i}" for i in range(1, 101)}
    final_pins = {item.id: item.content for item in restored.inputs}
    assert all(final_pins[item.id] == item.content for item in trial.inputs)
    assert {path.name for path in destination.root.iterdir() if path.is_file()} == {
        destination.intent, destination.snapshot,
    }
    assert len(tuple((destination.root / "reads").glob("*"))) == 98
    for item in restored.inputs:
        placed = destination.root / item.path
        if item.sources[0].accession in {"ERR1", "ERR2"}:
            assert not placed.exists()
        else:
            assert Content.from_bytes(placed.read_bytes()) == item.content


class _InterruptedTransfer(_RecordingTransfer):
    def __init__(self, objects):
        super().__init__(objects)
        self.interrupted = False

    def acquire(self, requests, *, policy, budget):
        results = []
        for request in requests:
            if request.source.accession != "ERR2" or self.interrupted:
                results.extend(super().acquire((request,), policy=policy, budget=budget))
                continue
            self.interrupted = True
            self.sources.append(request.source)
            expected = self.objects[request.source]
            partial = expected[:4]
            with budget.reserve(len(expected)) as reservation:
                reservation.consume(len(partial))
                request.staging_path.write_bytes(partial)
            results.append(TransferResult(
                request.key, request.source, TransferStatus.INTERRUPTED, len(partial),
                diagnostics=(Diagnostic(ErrorCode.TRANSFER_INTERRUPTED, "Injected partial transfer"),),
            ))
        return tuple(results)


class _InterruptedMaterializer(MemoryMaterializer):
    def __init__(self, storage):
        super().__init__(storage)
        self.interrupted = False

    def materialize(self, plan, *, policy, constraints):
        if self.interrupted:
            return super().materialize(plan, policy=policy, constraints=constraints)
        self.interrupted = True
        super().materialize(replace(plan, placements=plan.placements[:1]), policy=policy, constraints=constraints)
        raise InterruptedError("injected interruption after the first placement")


class _InterruptedCache:
    """A file-backed cache writer with private staging and verified publication."""

    def __init__(self, root, storage):
        self.root = root
        self.objects = root / "objects"
        self.objects.mkdir(parents=True)
        self.storage = storage
        self.interrupted = False
        self.published = {}

    @contextmanager
    def writer(self, query):
        path = self.objects / ".test-staging"
        assert not path.exists()
        try:
            yield _CacheWriter(self, path, query)
        finally:
            path.unlink(missing_ok=True)

    def find(self, queries):
        return self.storage.find(queries, policy=ExecutionPolicy())

    def usage(self):
        size = sum(content.size for content in self.published)
        return CacheStats(len(self.published), size, size)

    def verify(self, contents):
        return tuple(self.storage.verify(self.published[content], expected=content) for content in contents)

    def rebuild_index(self):
        raise AssertionError("Cache rebuild is outside the synchronization test")

    def plan_removal(self, contents):
        raise AssertionError("Cache removal is outside the synchronization test")

    def remove(self, plan):
        raise AssertionError("Cache removal is outside the synchronization test")


class _CacheWriter:
    def __init__(self, cache, path, query):
        self._cache = cache
        self.staging_path = path
        self.existing = cache.published.get(query.content)

    def commit(self, content):
        data = self.staging_path.read_bytes()
        assert Content.from_bytes(data) == content
        if data == b"file for ERR2\n" and not self._cache.interrupted:
            self._cache.interrupted = True
            raise InterruptedError("injected interruption before cache publication")
        location = self._cache.storage.add(self._cache.objects / content.sha256, data)
        self._cache.published[content] = location
        return location


@pytest.mark.parametrize("interruption", ["transfer", "placement", "cache"])
def test_at54_sync_retry_preserves_adopted_membership_and_valid_bytes(tmp_path, interruption):
    files, tx, _, provider, planner, transfer, executor = _environment(
        tmp_path / "project", tmp_path / "staging", 3,
        transfer_class=_InterruptedTransfer if interruption == "transfer" else _RecordingTransfer,
        materializer_class=_InterruptedMaterializer if interruption == "placement" else MemoryMaterializer,
        cache_class=_InterruptedCache if interruption == "cache" else None,
    )
    intent = Intent((Request("reads", "geo", accession="GSE1", distribution="ena_fastq"),))
    write_intent(files.root / files.intent, intent)
    request = PlanRequest(PlanOperation.SYNC, project=tx.view(files))
    original_plan = planner.plan(request)
    first = executor.execute(original_plan)
    failed_service = {
        "transfer": transfer, "placement": planner.materializer, "cache": executor.cache,
    }[interruption]
    assert failed_service.interrupted

    after_failure = tx.view(files)
    checkpoint = after_failure.pending or after_failure.snapshot
    assert checkpoint is not None
    assert len(checkpoint.inputs) == 3
    assert {item.sources[0].accession for item in checkpoint.inputs} == {"ERR1", "ERR2", "ERR3"}
    missing = {item.sources[0].accession for item in checkpoint.inputs if not (files.root / item.path).exists()}
    if interruption == "transfer":
        assert after_failure.snapshot is None
        assert {item.sources[0].accession for item in checkpoint.inputs if item.content is None} == {"ERR2"}
        assert missing == {"ERR2"}
        assert any(item.code is ErrorCode.TRANSFER_INTERRUPTED for item in first.diagnostics)
    elif interruption == "placement":
        assert after_failure.snapshot is not None
        assert len(missing) == 2
        assert any(item.code is ErrorCode.IO_ERROR and item.severity is Severity.ERROR for item in first.diagnostics)
    else:
        assert after_failure.snapshot is not None
        assert not missing
        assert len(executor.cache.published) == 2
        assert not (executor.cache.objects / ".test-staging").exists()
        assert all(
            Content.from_bytes(location.path.read_bytes()) == content
            for content, location in executor.cache.published.items()
        )
        assert any(item.code is ErrorCode.IO_ERROR and item.severity is Severity.WARNING for item in first.diagnostics)

    provider.distributions["reads"], _ = _catalogue(5)
    resolves_after_adoption = list(provider.resolve_calls)
    retry_plan = planner.plan(replace(request, project=after_failure))
    transfers_before_retry = len(transfer.sources)
    final = executor.execute(retry_plan)
    assert final.project is not None, final.diagnostics
    assert final.project.snapshot is not None, final.diagnostics
    assert final.project.pending is None
    assert provider.resolve_calls == resolves_after_adoption
    retried = transfer.sources[transfers_before_retry:]
    assert {source.accession for source in retried} == missing
    assert len(retried) == len(missing)
    assert {item.sources[0].accession for item in final.project.snapshot.inputs} == {"ERR1", "ERR2", "ERR3"}
    for item in final.project.snapshot.inputs:
        path = files.root / item.path
        assert Content.from_bytes(path.read_bytes()) == item.content
