"""Regression tests for source changes and the Pending checkpoint."""

from dataclasses import replace

from mona.contracts.common import InputScope, ProjectFiles, Selector, SelectorKind
from mona.contracts.resolution import PlanOperation, PlanRequest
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
from mona.core.models import Content, LogicalInput, Source
from mona.core.pending import PendingResolution
from mona.core.snapshot import RequestResolution, Snapshot, write_snapshot
from mona.resolution.execution import SyncExecutor
from mona.resolution.pending import PendingController
from mona.resolution.planning import (
    Acquisition,
    ResolutionPlanner,
    ResolutionPlanRequest,
)

from .doubles import (
    MemoryMaterializer,
    MemoryProvider,
    MemoryProviders,
    MemoryStorage,
    MemoryTransfer,
)
from .transactions import FileProjectTransaction


def project_with_sources(tmp_path, keys):
    contents = {key: Content.from_bytes(key.encode()) for key in keys}
    source = {key: Source("url", url=f"https://old.example.org/{key}") for key in keys}
    prior = Intent(tuple(Request(key, "url", url=source[key].url, output=key) for key in keys))
    snapshot = Snapshot(
        tuple(LogicalInput(key, key, (source[key],), contents[key]) for key in keys),
        tuple(RequestResolution(request.key, request.fingerprint, (request.key,)) for request in prior.requests),
        prior.fingerprint,
    )
    files = ProjectFiles(tmp_path)
    write_snapshot(tmp_path / files.snapshot, snapshot)
    return files, prior, snapshot


def ports(tmp_path, files, intent, distributions, bodies):
    write_intent(tmp_path / files.intent, intent)
    transaction = FileProjectTransaction()
    cache = MemoryStorage()
    provider = MemoryProvider(
        "url", {
            key: DistributionSet(key, ResolutionStatus.COMPLETE, (distribution,))
            for key, distribution in distributions.items()
        },
        bodies,
    )
    planner = ResolutionPlanner(
        MemoryProviders(provider), cache, materializer=MemoryMaterializer(cache), staging_root=tmp_path,
    )
    transfer = MemoryTransfer(bodies)
    sync = SyncExecutor(
        planner, transfer, pending=PendingController(transaction), transactions=transaction,
    )
    return transaction, cache, planner, transfer, sync


def one(key):
    return InputScope(False, (Selector(SelectorKind.LOGICAL_INPUT, key),))


def test_partial_rebinding_cannot_promote_an_unchecked_new_source_using_the_old_cache(tmp_path):
    files, prior, old = project_with_sources(tmp_path, ("a", "b"))
    sources = {key: Source("url", url=f"https://new.example.org/{key}") for key in ("a", "b")}
    objects = {
        **{source: body for source, body in zip(sources.values(), (b"a", b"x"), strict=True)},
        **{replace(sources[key], checksums={"sha256": item.content.sha256}): body
           for key, item, body in zip(sources, old.inputs, (b"a", b"x"), strict=True)},
    }
    edited = Intent(tuple(replace(request, url=sources[request.key].url) for request in prior.requests))
    transaction, cache, planner, transfer, sync = ports(
        tmp_path, files, edited,
        {key: Distribution(source, DistributionEvidence(size=1)) for key, source in sources.items()},
        objects,
    )
    for item in old.inputs:
        cache.add(tmp_path / "cache" / item.id, item.id.encode())
    original = (tmp_path / files.snapshot).read_bytes()
    request = ResolutionPlanRequest(
        PlanOperation.SYNC, project=transaction.view(files), scope=one("a"), rebind_ids=("a", "b"),
    )
    partial = planner.plan(request)
    if partial.assessment.adopted is not None and not partial.totals.blockers:
        unresolved_source = next(item for item in partial.assessment.adopted.inputs if item.id == "b")
        assert unresolved_source.content is None
    sync.execute(partial)
    paused = transaction.view(files)
    assert (tmp_path / files.snapshot).read_bytes() == original
    assert paused.snapshot == old
    if paused.pending is not None:
        assert next(item for item in paused.pending.inputs if item.id == "b").content is None

    resumed = replace(request, project=paused, scope=one("b") if paused.pending is not None else InputScope())
    sync.execute(planner.plan(resumed))
    assert (tmp_path / files.snapshot).read_bytes() == original
    assert transaction.view(files).snapshot == old
    assert any(row.source.url == sources["b"].url for row in transfer.calls)
    old_target = tmp_path / "old-definition"
    old_target.mkdir()
    restored = sync.run(PlanRequest(PlanOperation.RESTORE, snapshot=old, target=old_target))
    assert restored.materialization is not None and restored.materialization.complete
    assert (old_target / "a").read_bytes() == b"a"
    assert (old_target / "b").read_bytes() == b"b"


def test_added_md5_on_same_url_cannot_be_accepted_via_the_unchanged_pin(tmp_path):
    files, prior, old = project_with_sources(tmp_path, ("a",))
    expected = "0" * 32
    base_source = old.inputs[0].sources[0]
    source = replace(base_source, checksums={"md5": expected})
    with_expected_sha = replace(source, checksums={**source.checksums, "sha256": old.inputs[0].content.sha256})
    edited = Intent((replace(prior.requests[0], expected_checksums={"md5": expected}),))
    transaction, cache, planner, transfer, sync = ports(
        tmp_path, files, edited,
        {"a": Distribution(base_source, DistributionEvidence(size=1))},
        {base_source: b"a", source: b"a", with_expected_sha: b"a"},
    )
    cache.add(tmp_path / "cache" / "a", b"a")
    original = (tmp_path / files.snapshot).read_bytes()
    plan = planner.plan(ResolutionPlanRequest(PlanOperation.SYNC, project=transaction.view(files)))
    assert plan.totals.blockers or all(row.action not in {Acquisition.REUSE, Acquisition.PLACED}
                                       for row in plan.assessment.inputs)
    sync.execute(plan)
    assert not transfer.calls or any(
        evidence.algorithm == "md5" and evidence.checksum == expected
        for row in transfer.calls
        for evidence in row.evidence.checksums
    )
    assert (tmp_path / files.snapshot).read_bytes() == original
    assert transaction.view(files).snapshot == old


def test_source_fallback_preserves_identity_established_by_current_evidence(tmp_path):
    primary = Source("url", url="https://a.example.org/primary")
    secondary = Source("url", url="https://b.example.org/secondary")
    pinned = Content.from_bytes(b"a")
    evidence = DistributionEvidence(
        size=pinned.size,
        checksums=(ChecksumEvidence("sha256", pinned.sha256, EvidenceBasis.CURRENT_UPSTREAM),),
    )

    class FallbackProvider(MemoryProvider):
        def inspect(self, sources, *, policy):
            return tuple(
                UpstreamObservation(source, UpstreamStatus.AVAILABLE, Distribution(
                    source, evidence if source == primary else DistributionEvidence(size=1),
                ))
                for source in sources
            )

    def run(location, *, cached):
        location.mkdir()
        intent = Intent((Request("a", "url", url=primary.url, output="a"),))
        files = ProjectFiles(location)
        write_intent(location / files.intent, intent)
        transaction = FileProjectTransaction()
        pending = PendingController(transaction)
        initial = pending.adopt(
            transaction.view(files), PendingResolution(
                (LogicalInput("a", "a", (primary, secondary)),),
                (RequestResolution("a", intent.requests[0].fingerprint, ("a",)),),
                intent.fingerprint,
            ),
        )
        storage = MemoryStorage()
        if cached:
            storage.add(location / "cache" / "a", b"a")
        bodies = {secondary: b"x"}
        planner = ResolutionPlanner(
            MemoryProviders(FallbackProvider("url", {}, bodies)), storage,
            materializer=MemoryMaterializer(storage), staging_root=location,
        )
        transfer = MemoryTransfer(bodies)
        executor = SyncExecutor(planner, transfer, pending=pending, transactions=transaction)
        executor.run(ResolutionPlanRequest(PlanOperation.SYNC, project=initial))
        return transaction.view(files), transfer

    warm, reused = run(tmp_path / "warm-cache", cached=True)
    assert warm.snapshot is not None
    assert warm.snapshot.inputs[0].content == pinned
    assert not reused.calls
    cold, fallback = run(tmp_path / "cold-cache", cached=False)
    assert cold.snapshot is None
    assert cold.pending is not None
    assert cold.pending.inputs[0].content is None
    assert fallback.calls
    assert fallback.calls[0].expected == pinned or any(
        datum.algorithm == "sha256" and datum.checksum == pinned.sha256
        for datum in fallback.calls[0].evidence.checksums
    )


def test_conflicting_sizes_cannot_share_one_verified_current_checksum_transfer(tmp_path):
    fixed = Content.from_bytes(b"a")
    declared = tuple(Request(key, "url", url=f"https://example.org/{key}", output=key) for key in ("a", "b"))
    sources = {item.key: Source("url", url=item.url) for item in declared}
    expected_sizes = {"a": 1, "b": 2}
    distributions = {
        key: Distribution(source, DistributionEvidence(
            size=expected_sizes[key], checksums=(
                ChecksumEvidence("sha256", fixed.sha256, EvidenceBasis.CURRENT_UPSTREAM),
            ),
        ))
        for key, source in sources.items()
    }
    bodies = {
        replace(source, checksums={"sha256": fixed.sha256}): b"a" for source in sources.values()
    }
    files = ProjectFiles(tmp_path)
    transaction, _, planner, transfer, sync = ports(tmp_path, files, Intent(declared), distributions, bodies)
    plan = planner.plan(ResolutionPlanRequest(PlanOperation.SYNC, project=transaction.view(files)))
    if not plan.totals.blockers:
        assert plan.totals.new_download_contents == 2
        sync.execute(plan)
        assert len(transfer.calls) == 2
        pending = transaction.view(files).pending
        assert len(pending.unpinned) == 1
        assert [item.content for item in sorted(pending.inputs, key=lambda item: item.path)] == [fixed, None]
    assert transaction.view(files).snapshot is None
