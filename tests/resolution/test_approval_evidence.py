"""Bind Pending acquisition approval to cache-independent source evidence."""

from hashlib import md5

import pytest

from mona.contracts.common import ProjectFiles
from mona.contracts.diagnostics import ErrorCode
from mona.contracts.resolution import ApprovalLimits, PlanOperation, PlanRequest
from mona.contracts.sources import (
    ChecksumEvidence,
    Distribution,
    DistributionEvidence,
    DistributionSet,
    EvidenceBasis,
    ResolutionStatus,
    UpstreamObservation,
    UpstreamStatus,
)
from mona.core.intent import Intent, Request, write_intent
from mona.core.models import LogicalInput, Source
from mona.core.pending import PendingResolution
from mona.core.snapshot import RequestResolution, Snapshot, write_snapshot
from mona.resolution.execution import SyncExecutor
from mona.resolution.pending import PendingController
from mona.resolution.planning import (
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


class CurrentChecksumProvider(MemoryProvider):
    algorithm = "sha256"

    def inspect(self, sources, *, policy):
        assert not policy.offline
        self.inspect_calls.append(sources)
        observations = []
        for source in sources:
            body = self.objects[source]
            checksum = bytes_content(body).sha256 if self.algorithm == "sha256" else md5(
                body, usedforsecurity=False,
            ).hexdigest()
            evidence = DistributionEvidence(
                size=len(body),
                checksums=(ChecksumEvidence(self.algorithm, checksum, EvidenceBasis.CURRENT_UPSTREAM),),
            )
            observations.append(UpstreamObservation(source, UpstreamStatus.AVAILABLE, Distribution(source, evidence)))
        return tuple(observations)


def _pending_unpinned(root, algorithm):
    source = Source("url", url="https://files.example.org/one")
    intent = Intent((Request("one", "url", url=source.url, output="one.bin"),))
    files = ProjectFiles(root)
    write_intent(root / files.intent, intent)
    transactions = FileProjectTransaction()
    pending = PendingController(transactions)
    project = pending.adopt(transactions.view(files), PendingResolution(
        (LogicalInput("one", "one.bin", (source,)),),
        (RequestResolution("one", intent.requests[0].fingerprint, ("one",)),),
        intent.fingerprint,
    ))
    provider = CurrentChecksumProvider("url", {}, {source: b"old"})
    provider.algorithm = algorithm
    storage = MemoryStorage()
    transfer = MemoryTransfer(provider.objects)
    planner = ResolutionPlanner(
        MemoryProviders(provider), storage, materializer=MemoryMaterializer(storage), staging_root=root,
    )
    executor = SyncExecutor(planner, transfer, pending=pending, transactions=transactions)
    plan = planner.plan(PlanRequest(PlanOperation.SYNC, project=project))
    approval = StrictApproval().issue(plan, limits=ApprovalLimits(max_download_bytes=3))
    assert plan.totals.new_download_bytes == 3
    return files, transactions, source, provider, storage, transfer, executor, plan, approval


@pytest.mark.parametrize("algorithm", ["sha256", "md5"])
def test_pending_current_checksum_change_violates_approval(tmp_path, algorithm):
    files, transactions, source, provider, _, transfer, executor, plan, approval = _pending_unpinned(
        tmp_path, algorithm,
    )
    provider.objects[source] = b"new"

    result = executor.execute(plan, approval=approval)

    assert [diagnostic.code for diagnostic in result.diagnostics if diagnostic.code is ErrorCode.APPROVAL_MISMATCH]
    assert not transfer.calls
    assert transactions.view(files).pending == plan.request.project.pending
    assert not (files.root / files.snapshot).exists()
    assert not (files.root / "one.bin").exists()


@pytest.mark.parametrize("algorithm", ["sha256", "md5"])
def test_pending_current_checksum_allows_approved_transfer_to_become_cache_reuse(tmp_path, algorithm):
    files, transactions, _, _, storage, transfer, executor, plan, approval = _pending_unpinned(
        tmp_path, algorithm,
    )
    storage.add(tmp_path / "cache" / "same-bytes", b"old")

    result = executor.execute(plan, approval=approval)

    assert result.received_bytes == 0
    assert not transfer.calls
    assert (files.root / "one.bin").read_bytes() == b"old"
    assert transactions.view(files).snapshot.inputs[0].content == bytes_content(b"old")


def test_rebinding_same_bytes_keeps_logical_role_separate_from_source_read_role(tmp_path):
    files = ProjectFiles(tmp_path)
    local = Source("local")
    old_request = Request("one", "local", path="original.bin", output="one.bin")
    old_intent = Intent((old_request,))
    pinned = bytes_content(b"fixed")
    snapshot = Snapshot(
        (LogicalInput("one", "one.bin", (local,), pinned),),
        (RequestResolution("one", old_request.fingerprint, ("one",)),),
        old_intent.fingerprint,
    )
    write_snapshot(tmp_path / files.snapshot, snapshot)

    source = Source(
        "url", url="https://files.example.org/one",
        metadata={"read_role": "R1", "read_role_basis": "filename"},
    )
    request = Request("one", "url", url=source.url, output="one.bin")
    write_intent(tmp_path / files.intent, Intent((request,)))
    transactions = FileProjectTransaction()
    provider = MemoryProvider("url", {"one": DistributionSet(
        "one", ResolutionStatus.COMPLETE, (Distribution(source, DistributionEvidence(size=pinned.size)),),
    )}, {source: b"fixed"})
    storage = MemoryStorage()
    transfer = MemoryTransfer(provider.objects)
    planner = ResolutionPlanner(
        MemoryProviders(provider), storage, materializer=MemoryMaterializer(storage), staging_root=tmp_path,
    )
    executor = SyncExecutor(planner, transfer, pending=PendingController(transactions), transactions=transactions)

    result = executor.run(ResolutionPlanRequest(
        PlanOperation.SYNC, project=transactions.view(files), rebind_ids=("one",),
    ))

    assert result.project is not None, result.diagnostics
    rebound = result.project.snapshot
    assert rebound is not None and rebound.snapshot_id != snapshot.snapshot_id, result.diagnostics
    assert rebound.inputs[0].id == snapshot.inputs[0].id
    assert rebound.inputs[0].content == pinned
    assert rebound.inputs[0].role == snapshot.inputs[0].role
    assert rebound.inputs[0].sources[0].metadata["read_role"] == "R1"
    assert rebound.dataset_id == snapshot.dataset_id
