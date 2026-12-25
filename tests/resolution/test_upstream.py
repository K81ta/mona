import gzip
from dataclasses import replace

import pytest

from mona.contracts.common import (
    ExecutionPolicy,
    InputScope,
    ProjectFiles,
    Selector,
    SelectorKind,
)
from mona.contracts.diagnostics import ErrorCode
from mona.contracts.resolution import ChangeKind, PlanOperation, PlanRequest
from mona.contracts.sources import (
    ChecksumEvidence,
    Distribution,
    DistributionEvidence,
    DistributionSet,
    EvidenceBasis,
    Provider,
    ProviderRegistry,
    ResolutionStatus,
    UpstreamObservation,
    UpstreamStatus,
)
from mona.core.intent import Intent, Request, write_intent
from mona.core.models import (
    Content,
    LogicalInput,
    LogicalInputOrigin,
    Source,
    initial_logical_input_id,
)
from mona.core.snapshot import (
    RequestResolution,
    Snapshot,
    dumps_snapshot,
    write_snapshot,
)
from mona.resolution.pending import PendingController
from mona.resolution.planning import ResolutionPlanner
from mona.resolution.upstream import UpstreamInspector

from .doubles import (
    MemoryMaterializer,
    MemoryProvider,
    MemoryProviders,
    MemoryStorage,
    MemoryTransfer,
)
from .transactions import FileProjectTransaction


class _Catalogue:
    name = "ena"

    def __init__(self, distributions, *, observations=None, status=ResolutionStatus.COMPLETE):
        self.distributions = distributions
        self.observations = observations
        self.status = status
        self.inspected = []
        self.resolved = []

    def search(self, query, *, policy):
        pytest.fail("An upstream inspection must not perform an accession search")

    def resolve(self, request, *, policy):
        assert policy.network_allowed
        self.resolved.append(request)
        return DistributionSet(request.key, self.status, self.distributions)

    def inspect(self, sources, *, policy):
        assert policy.network_allowed
        self.inspected.append(sources)
        if self.observations is not None:
            return self.observations
        return tuple(UpstreamObservation(source, UpstreamStatus.AVAILABLE) for source in reversed(sources))

    def locate(self, source, *, policy, public_only=False):
        return ()


class _Providers:
    def __init__(self, catalogue):
        self.catalogue = catalogue
        self.calls = []

    def names(self):
        return ("ena",)

    def get(self, name):
        self.calls.append(name)
        assert name == "ena"
        return self.catalogue


def _distribution(run):
    accession = f"ERR{run + 1000}"
    filename = f"{accession}.fq.gz"
    source = Source("ena", accession, "fastq", filename, f"https://example.org/{filename}",
                    {"run": accession, "bioproject": "PRJEB800"})
    return Distribution(source, suggested_path=f"reads/{filename}")


def _frozen(distributions, *, payload=b"fixed", objects=None):
    request = Request("reads", "ena", accession="PRJEB800", distribution="fastq")
    intent = Intent((request,))
    inputs = tuple(LogicalInput(
        initial_logical_input_id(LogicalInputOrigin(request.key, dist.source, dist.suggested_path, dist.occurrence_key)),
        dist.suggested_path, (dist.source,), Content.from_bytes(payload if objects is None else objects[dist.source]),
    ) for dist in distributions)
    return intent, Snapshot(inputs, (RequestResolution(request.key, request.fingerprint,
                                                       tuple(item.id for item in inputs)),), intent.fingerprint)


def test_at05_upstream_only_reports_ten_new_unadopted_runs():
    before = tuple(_distribution(index) for index in range(100))
    after = tuple(_distribution(index) for index in range(110))
    intent, snapshot = _frozen(before)
    recorded = dumps_snapshot(snapshot)
    catalogue = _Catalogue(tuple(reversed(after)))
    registry = _Providers(catalogue)
    assert isinstance(catalogue, Provider) and isinstance(registry, ProviderRegistry)
    inspector = UpstreamInspector(registry)

    report = inspector.inspect(snapshot, intent=intent)
    added = [change for change in report.changes.changes if change.field == "upstream.member_added"]
    assert len(added) == 10
    assert {change.after.value[1] for change in added} == {dist.source.accession for dist in after[100:]}
    assert all(change.kind is ChangeKind.MEMBERSHIP_CHANGED and not change.before.present for change in added)
    assert len(report.observations) == 100
    assert not any(change.field == "upstream.member_removed" for change in report.changes.changes)
    assert dumps_snapshot(snapshot) == recorded and len(snapshot.inputs) == 100
    assert catalogue.resolved == [intent.requests[0]]
    catalogue.distributions = after
    assert report.changes == inspector.inspect(snapshot, intent=intent).changes


def test_at05_restore_is_frozen_and_explicit_update_adopts_new_members(tmp_path):
    from mona.resolution.execution import SyncExecutor

    catalogue = []
    objects = {}
    for index in range(110):
        distribution = _distribution(index)
        data = f"original bytes of {distribution.source.accession}\n".encode()
        content = Content.from_bytes(data)
        source = replace(distribution.source, checksums={"sha256": content.sha256})
        evidence = DistributionEvidence(
            size=content.size, checksums=(ChecksumEvidence("sha256", content.sha256, EvidenceBasis.CURRENT_UPSTREAM),),
        )
        catalogue.append(replace(distribution, source=source, evidence=evidence))
        objects[source] = data
    intent, snapshot = _frozen(catalogue[:100], objects=objects)
    project_root, staging = (tmp_path / name for name in ("project", "staging"))
    project_root.mkdir()
    staging.mkdir()
    files = ProjectFiles(project_root)
    write_intent(project_root / files.intent, intent)
    write_snapshot(project_root / files.snapshot, snapshot)
    recorded = (project_root / files.snapshot).read_bytes()
    provider = MemoryProvider("ena", {"reads": DistributionSet("reads", ResolutionStatus.COMPLETE, tuple(catalogue))},
                              objects)
    registry = MemoryProviders(provider)
    storage = MemoryStorage()
    for item in snapshot.inputs:
        storage.add(tmp_path / "cache" / item.sources[0].accession, objects[item.sources[0]])
    planner = ResolutionPlanner(registry, storage, materializer=MemoryMaterializer(storage), staging_root=staging)
    tx = FileProjectTransaction()
    transfer = MemoryTransfer(objects)
    executor = SyncExecutor(planner, transfer, pending=PendingController(tx), transactions=tx, load_project=tx.view)

    restored = tmp_path / "frozen-restore"
    restore = planner.plan(PlanRequest(PlanOperation.RESTORE, snapshot=snapshot, target=restored))
    assert restore.totals.logical_inputs == 100 and not provider.resolve_calls
    restore_result = executor.execute(restore)
    assert restore_result.materialization is not None and restore_result.materialization.complete, restore_result
    assert len(tuple((restored / "reads").iterdir())) == 100
    assert not transfer.calls and not provider.resolve_calls

    observed = UpstreamInspector(registry).inspect(snapshot, intent=intent)
    assert sum(change.field == "upstream.member_added" for change in observed.changes.changes) == 10
    assert (project_root / files.snapshot).read_bytes() == recorded
    assert not (project_root / files.pending).exists() and not transfer.calls

    update = planner.plan(PlanRequest(
        PlanOperation.UPDATE, project=tx.view(files), policy=ExecutionPolicy(allow_content_change=True),
    ))
    assert update.totals.logical_inputs == 110
    result = executor.execute(update)
    assert result.project is not None and result.project.snapshot is not None, result
    assert len(result.project.snapshot.inputs) == 110
    assert result.project.pending is None and not (project_root / files.pending).exists()
    assert {call.source.accession for call in transfer.calls} == {row.source.accession for row in catalogue[100:]}
    assert len(tuple((restored / "reads").iterdir())) == 100


def test_partial_or_failed_catalogue_cannot_declare_old_members_gone():
    before = (_distribution(0), _distribution(1))
    intent, snapshot = _frozen(before)
    catalogue = _Catalogue((_distribution(1), _distribution(2)), status=ResolutionStatus.PARTIAL)
    inspector = UpstreamInspector(_Providers(catalogue))
    incomplete = inspector.inspect(snapshot, intent=intent).changes
    assert sum(change.field == "upstream.member_added" for change in incomplete.changes) == 1
    assert not any(change.field == "upstream.member_removed" for change in incomplete.changes)
    assert any(change.field == "upstream.members" and not change.after.known for change in incomplete.changes)
    catalogue.status = ResolutionStatus.COMPLETE
    complete = inspector.inspect(snapshot, intent=intent).changes
    assert sum(change.field == "upstream.member_removed" for change in complete.changes) == 1


def test_upstream_membership_preserves_distinct_occurrences_of_the_same_source():
    first = replace(_distribution(0), occurrence_key="first")
    new = replace(first, occurrence_key="second", suggested_path="reads/second.fq.gz")
    intent, snapshot = _frozen((first,))
    inspector = UpstreamInspector(_Providers(_Catalogue((new, first))))
    added = [change for change in inspector.inspect(snapshot, intent=intent).changes.changes
             if change.field == "upstream.member_added"]
    assert len(added) == 1 and added[0].after.value[-1] == "second"
    retained = replace(snapshot.inputs[0], id="inherited")
    inherited = replace(snapshot, inputs=(retained,), requests=(
        replace(snapshot.requests[0], members=(retained.id,)),
    ))
    report = inspector.inspect(inherited, intent=intent).changes
    assert any(change.field == "upstream.member_correspondence" for change in report.changes)
    assert not any(change.field == "upstream.member_added" for change in report.changes)


def test_observations_classify_location_metadata_new_release_absence_and_uncertainty():
    old_distributions = tuple(_distribution(index) for index in range(7))
    _, snapshot = _frozen(old_distributions)
    locator, metadata, release, missing, updated, unknown, measured = (row.source for row in old_distributions)
    recorded = dumps_snapshot(snapshot)
    pin = snapshot.inputs[0].content
    located = replace(old_distributions[0], source=replace(locator, url="https://mirror.example.org/a"))
    described = replace(old_distributions[1], source=replace(metadata, metadata={**metadata.metadata, "title": "new"}))
    current = DistributionEvidence(
        pin.size + 1, (ChecksumEvidence("sha256", "a" * 64, EvidenceBasis.CURRENT_UPSTREAM),),
    )
    observations = (
        UpstreamObservation(locator, UpstreamStatus.LOCATOR_CHANGED, located),
        UpstreamObservation(metadata, UpstreamStatus.METADATA_CHANGED, described),
        UpstreamObservation(release, UpstreamStatus.RELEASE_ADDED, _distribution(700)),
        UpstreamObservation(missing, UpstreamStatus.DISTRIBUTION_REMOVED),
        UpstreamObservation(updated, UpstreamStatus.AVAILABLE, Distribution(updated, current)),
        UpstreamObservation(unknown, UpstreamStatus.UNKNOWN),
        UpstreamObservation(measured, UpstreamStatus.AVAILABLE, Distribution(measured, DistributionEvidence(
            pin.size, (ChecksumEvidence("sha256", pin.sha256, EvidenceBasis.MEASURED_BYTES),),
        ))),
    )
    report = UpstreamInspector(_Providers(_Catalogue((), observations=observations))).inspect(snapshot)
    fields = {change.field for change in report.changes.changes}
    assert {
        "upstream.locator_changed", "upstream.metadata_changed", "upstream.release_added",
        "upstream.distribution_removed", "upstream.checksum_changed", "upstream.size_changed",
        "upstream.unknown", "upstream.content",
    } == fields
    assert {row.status for row in report.observations} >= {UpstreamStatus.AVAILABLE, UpstreamStatus.UNKNOWN}
    assert not any(change.kind is ChangeKind.CONTENT_CHANGED for change in report.changes.changes)
    assert not any(change.logical_input_id == next(item.id for item in snapshot.inputs if measured in item.sources)
                   for change in report.changes.changes)
    assert dumps_snapshot(snapshot) == recorded


def test_at07_recompressed_gzip_is_a_content_mismatch_even_at_same_size():
    payload = b"@SRR1.1\nACTGACTG\n+\nIIIIIIII\n"
    original, recompressed = (gzip.compress(payload, mtime=timestamp) for timestamp in (0, 1))
    assert gzip.decompress(original) == gzip.decompress(recompressed) == payload
    assert len(original) == len(recompressed) and original != recompressed
    data = _distribution(0)
    _, snapshot = _frozen((data,), payload=original)
    pin = snapshot.inputs[0].content
    different = Content.from_bytes(recompressed)
    assert pin.id != different.id
    observed = UpstreamObservation(
        data.source, UpstreamStatus.AVAILABLE, replace(data, evidence=DistributionEvidence(
            size=different.size,
            checksums=(ChecksumEvidence("sha256", different.sha256, EvidenceBasis.MEASURED_BYTES),),
        )),
    )
    report = UpstreamInspector(_Providers(_Catalogue((), observations=(observed,)))).inspect(snapshot)
    assert len(report.changes.changes) == 1
    change = report.changes.changes[0]
    assert change.field == "upstream.content_changed" and change.kind is ChangeKind.CONTENT_CHANGED
    assert (change.before.value, change.after.value) == (pin.to_dict(), different.to_dict())
    assert report.changes.diagnostics[0].code is ErrorCode.CONTENT_MISMATCH
    assert snapshot.inputs[0].content == pin


def test_observation_of_another_concrete_member_cannot_establish_our_content():
    fixed, different = (_distribution(index) for index in range(2))
    _, snapshot = _frozen((fixed,))
    unrelated = UpstreamObservation(fixed.source, UpstreamStatus.CONTENT_CHANGED, different)
    report = UpstreamInspector(_Providers(_Catalogue((), observations=(unrelated,)))).inspect(snapshot)
    assert len(report.changes.changes) == 1
    change = report.changes.changes[0]
    assert change.kind is ChangeKind.UNRESOLVABLE and not change.after.known
    assert report.changes.diagnostics[0].code is ErrorCode.SOURCE_AMBIGUOUS


def test_offline_scoped_and_changed_intent_checks_do_not_reenumerate():
    selected, other = (_distribution(i) for i in range(2))
    intent, snapshot = _frozen((selected, other))
    catalogue = _Catalogue((selected, other))
    registry = _Providers(catalogue)
    inspector = UpstreamInspector(registry)
    offline = inspector.inspect(snapshot, intent=intent, policy=ExecutionPolicy(offline=True))
    assert all(row.status is UpstreamStatus.UNKNOWN for row in offline.observations)
    assert any(note.code is ErrorCode.OFFLINE for note in offline.changes.diagnostics)
    assert not registry.calls
    scoped = inspector.inspect(
        snapshot, intent=intent, scope=InputScope(False, (Selector(SelectorKind.RUN, selected.source.accession),)),
    )
    assert tuple(row.source for row in scoped.observations) == (selected.source,)
    assert catalogue.inspected == [(selected.source,)] and not catalogue.resolved
    changed = Intent((replace(intent.requests[0], runs=(selected.source.accession,)),))
    report = inspector.inspect(snapshot, intent=changed)
    assert not catalogue.resolved
    assert any(note.code is ErrorCode.PROJECT_CHANGED for note in report.changes.diagnostics)
