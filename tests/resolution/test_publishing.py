import gzip
import hashlib
import json
from dataclasses import replace
from datetime import datetime
from unittest.mock import create_autospec

import pytest

from mona.contracts.common import (
    CompletenessStatus,
    ExecutionPolicy,
    InputScope,
    Selector,
    SelectorKind,
    WritePurpose,
)
from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError
from mona.contracts.resolution import (
    ApprovalLimits,
    PlanOperation,
    PlanRequest,
    PublicationRequest,
    PublicVerificationRequest,
    PublicVerifier,
    Publisher,
    SourceRebinding,
    SourceRestorationStatus,
)
from mona.contracts.sources import Provider, ProviderRegistry, TransportLocation
from mona.contracts.storage import (
    Storage,
    Transfer,
    TransferResult,
    TransferStatus,
)
from mona.core.binding import Binding, Child
from mona.core.canonical import digest
from mona.core.models import Content, LogicalInput, Selection, Source
from mona.core.snapshot import (
    Citation,
    ImportedInput,
    ImportRecord,
    RequestResolution,
    Snapshot,
    SnapshotMetadata,
    dumps_snapshot,
)
from mona.resolution.execution import SyncExecutor
from mona.resolution.planning import ResolutionPlanner, StrictApproval
from mona.resolution.publishing import SourcePublisher
from mona.resolution.verification import (
    IndependentPublicVerifier,
    dumps_public_verification,
)

from .doubles import MemoryMaterializer, MemoryStorage

LOCAL = Source("local")
A = Source("url", url="https://example.org/a")
B = Source("url", url="https://example.org/b")
C = Source("url", url="https://example.org/c")
POLICY = ExecutionPolicy()


class PublishedRepository:
    """An anonymous provider and isolated streaming transfer double."""

    def __init__(self, bodies, *, locations=None, retry=(), fabricate=False):
        self.bodies = bodies
        self.locations = locations or {}
        self.retry = set(retry)
        self.fabricate = fabricate
        self.located = []
        self.requests = []
        self.registry = create_autospec(ProviderRegistry, instance=True, spec_set=True)
        self.registry.get.side_effect = self.get
        self.registry.names.return_value = ("url", "zenodo", "ena")
        self.transfer = create_autospec(Transfer, instance=True, spec_set=True)
        self.transfer.acquire.side_effect = self.acquire

    def get(self, name):
        if name not in self.registry.names():
            raise OperationError(Diagnostic(ErrorCode.UNSUPPORTED_PROVIDER, "Provider does not exist."))
        provider = create_autospec(Provider, instance=True, spec_set=True)
        provider.name = name
        provider.locate.side_effect = self.locate
        return provider

    def locate(self, source, *, policy, public_only=False):
        self.assert_policy(policy)
        assert public_only
        assert not source.metadata
        assert not source.checksums
        self.located.append(source)
        coordinate = source.url or source.member
        if coordinate in self.locations:
            return self.locations[coordinate]
        if coordinate not in self.bodies:
            raise OperationError(Diagnostic(ErrorCode.TARGET_NOT_FOUND, "Distribution does not exist."))
        return (TransportLocation(source.url or f"https://example.org/{source.member}"),)

    def acquire(self, requests, *, policy, budget):
        self.assert_policy(policy)
        results = []
        for request in requests:
            assert request.public_only
            assert request.expected is not None
            assert request.evidence.size == request.expected.size
            assert request.staging_path.parent.is_dir()
            assert request.staging_path.parent.stat().st_mode & 0o777 == 0o700
            assert not request.staging_path.exists()
            assert all(location.anonymous for location in request.locations)
            self.requests.append(request)
            received = 0
            try:
                payload = self.bodies[request.source.url or request.source.member]
                if request.source.url in self.retry:
                    with budget.reserve(request.expected.size) as reservation:
                        reservation.consume(1)
                        received += 1
                        if not self.fabricate:
                            request.staging_path.write_bytes(payload[:1])
                with budget.reserve(request.expected.size) as reservation:
                    reservation.consume(len(payload))
                    received += len(payload)
                    if not self.fabricate:
                        request.staging_path.write_bytes(payload)
                    measured = Content.from_bytes(payload)
                    expected_checksums = request.evidence.checksums
                    match = all(
                        hashlib.new(checksum.algorithm, payload).hexdigest() == checksum.checksum
                        for checksum in expected_checksums
                    )
                    if measured != request.expected or not match:
                        raise OperationError(Diagnostic(ErrorCode.CONTENT_MISMATCH, "Body verification failed."))
                    results.append(TransferResult(
                        request.key, request.source, TransferStatus.COMPLETE, received, content=measured
                    ))
            except OperationError as error:
                results.append(TransferResult(
                    request.key, request.source, TransferStatus.FAILED, received,
                    diagnostics=(error.diagnostic,),
                ))
        return tuple(results)

    @staticmethod
    def assert_policy(policy):
        assert not policy.use_private_cache
        assert not policy.use_shared_pools
        assert not policy.write_cache
        assert not policy.allow_copy
        assert not policy.allow_content_change
        assert not policy.allow_unknown_size


def fixed(item_id: str, data: bytes, *sources: Source) -> LogicalInput:
    return LogicalInput(item_id, f"sample/{item_id}.fq", sources, Content.from_bytes(data))


def definition(*inputs: LogicalInput, **options) -> Snapshot:
    return Snapshot(
        inputs,
        (RequestResolution("private-request", digest("request", {}), tuple(item.id for item in inputs)),),
        digest("intent", {}),
        **options,
    )


def codes(diagnostics):
    return {row.code for row in diagnostics}


def test_at_33_public_mismatch_despite_verified_cache_hit(tmp_path):
    snapshot = definition(fixed("input", b"fixed", A))
    pinned = snapshot.inputs[0].content
    cache = tmp_path / "cache-object"
    cached = MemoryStorage()
    cached.add(cache, b"fixed")
    store = create_autospec(Storage, instance=True, spec_set=True, wraps=cached)
    store.find.side_effect = cached.find
    store.verify.side_effect = cached.verify
    repository = PublishedRepository({A.url: b"wrong"})
    target = tmp_path / "restored"
    target.mkdir()
    planner = ResolutionPlanner(
        repository.registry, store, materializer=MemoryMaterializer(cached), staging_root=tmp_path,
    )
    ordinary = planner.plan(PlanRequest(PlanOperation.RESTORE, snapshot=snapshot, target=target))
    assert ordinary.totals.reusable_bytes == 5
    assert ordinary.totals.new_download_bytes == 0
    restored = SyncExecutor(planner, repository.transfer).execute(ordinary)
    assert restored.materialization is not None and restored.materialization.complete
    assert Content.from_bytes((target / snapshot.inputs[0].path).read_bytes()) == pinned
    assert not repository.requests
    store.reset_mock()

    checker = IndependentPublicVerifier(repository.registry, repository.transfer, staging_parent=tmp_path)
    assert isinstance(checker, PublicVerifier)
    original = dumps_snapshot(snapshot)
    plan = checker.plan(PublicVerificationRequest(snapshot))
    assert plan.expected_download_bytes == 5
    assert not repository.located
    report = checker.verify(plan)
    assert [row.status for row in report.sources] == [SourceRestorationStatus.MISMATCH]
    assert report.contents[0].publicly_restored is False
    assert report.publicly_restored is False
    assert report.received_bytes == 5
    assert codes(report.sources[0].diagnostics) == {ErrorCode.CONTENT_MISMATCH}
    assert dumps_snapshot(snapshot) == original
    assert cache.read_bytes() == b"fixed"
    assert set(tmp_path.iterdir()) == {cache, target}
    assert not store.mock_calls


def test_at_34_disappeared_source_and_verified_alternative(tmp_path):
    snapshot = definition(
        fixed("a", b"same", A, B),
        fixed("b", b"same", B),
        metadata=SnapshotMetadata(title="Unpublished project"),
    )
    repository = PublishedRepository({B.url: b"same"})
    verifier = IndependentPublicVerifier(
        repository.registry, repository.transfer, staging_parent=tmp_path, product_version="2.1.0"
    )
    plan = verifier.plan(PublicVerificationRequest(snapshot))
    assert plan.expected_download_bytes == 8
    assert [row.status for row in plan.targets] == [SourceRestorationStatus.NOT_CHECKED] * 3
    result = verifier.verify(plan)
    assert {(row.logical_input_id, row.source.url): row.status for row in result.sources} == {
        ("a", A.url): SourceRestorationStatus.UNAVAILABLE,
        ("a", B.url): SourceRestorationStatus.VERIFIED,
        ("b", B.url): SourceRestorationStatus.VERIFIED,
    }
    assert len(repository.requests) == 1
    assert result.publicly_restored is True
    assert result.contents[0].publicly_restored is True
    wire = json.loads(dumps_public_verification(result))
    assert wire["snapshot_id"] == snapshot.snapshot_id
    assert wire["dataset_id"] == snapshot.dataset_id
    assert wire["product_version"] == "2.1.0"
    assert datetime.fromisoformat(wire["checked_at"]).utcoffset().total_seconds() == 0
    assert wire["scope"] == {"all_inputs": True, "include": [], "exclude": []}
    assert wire["received_bytes"] == sum(row["received_bytes"] for row in wire["sources"]) == 4
    assert wire["failed_inputs"] == []
    assert "Unpublished project" not in json.dumps(wire)
    assert not tuple(tmp_path.iterdir())


def test_local_only_occurrence_counts_against_collection_even_when_content_is_public(tmp_path):
    snapshot = definition(fixed("private", b"same", LOCAL), fixed("public", b"same", B))
    repository = PublishedRepository({B.url: b"same"})
    verifier = IndependentPublicVerifier(repository.registry, repository.transfer, staging_parent=tmp_path)
    report = verifier.verify(verifier.plan(PublicVerificationRequest(snapshot)))
    assert report.contents[0].publicly_restored is True
    assert report.publicly_restored is False
    assert [row.status for row in report.sources] == [
        SourceRestorationStatus.LOCAL_ONLY, SourceRestorationStatus.VERIFIED,
    ]
    assert json.loads(dumps_public_verification(report))["failed_inputs"] == ["private"]

    scope = InputScope(False, (Selector(SelectorKind.LOGICAL_INPUT, "public"),))
    scoped = verifier.verify(verifier.plan(PublicVerificationRequest(snapshot, scope)))
    assert scoped.publicly_restored is True
    assert [row.logical_input_id for row in scoped.sources] == ["public"]


@pytest.mark.parametrize("policy", [
    ExecutionPolicy(offline=True), ExecutionPolicy(allow_download=False), ExecutionPolicy(max_download_bytes=2),
])
def test_disabled_or_over_ceiling_public_plan_starts_no_remote_requests(tmp_path, policy):
    snapshot = definition(fixed("input", b"abc", A))
    repository = PublishedRepository({A.url: b"abc"})
    verifier = IndependentPublicVerifier(repository.registry, repository.transfer, staging_parent=tmp_path, policy=policy)
    plan = verifier.plan(PublicVerificationRequest(snapshot))
    assert plan.expected_download_bytes == 3
    assert plan.diagnostics
    report = verifier.verify(plan)
    assert report.publicly_restored is None
    assert report.received_bytes == 0
    assert [row.status for row in report.sources] == [SourceRestorationStatus.NOT_CHECKED]
    assert not repository.located
    assert not repository.requests
    assert not tuple(tmp_path.iterdir())


def test_public_retry_and_failed_body_share_one_runtime_byte_budget(tmp_path):
    snapshot = definition(fixed("input", b"abc", A, B))
    repository = PublishedRepository({A.url: b"xyz", B.url: b"abc"}, retry=(A.url,))
    verifier = IndependentPublicVerifier(repository.registry, repository.transfer, staging_parent=tmp_path)
    plan = verifier.plan(PublicVerificationRequest(snapshot, max_download_bytes=6))
    assert plan.expected_download_bytes == 6
    report = verifier.verify(plan)
    assert [row.status for row in report.sources] == [
        SourceRestorationStatus.MISMATCH, SourceRestorationStatus.UNKNOWN,
    ]
    assert codes(report.sources[1].diagnostics) == {ErrorCode.BUDGET_EXCEEDED}
    assert report.received_bytes == 4
    assert report.publicly_restored is None
    assert json.loads(dumps_public_verification(report))["unresolved_inputs"] == ["input"]
    assert not tuple(tmp_path.iterdir())


@pytest.mark.parametrize("location", [
    TransportLocation("https://example.org/a", anonymous=False),
    TransportLocation("file:///tmp/private"),
    TransportLocation("http://127.0.0.1/private"),
    TransportLocation("https://user:secret@example.org/a"),
    TransportLocation("https://example.org/a%0a"),
])
def test_public_locator_requires_anonymous_safe_origin(tmp_path, location):
    snapshot = definition(fixed("input", b"abc", A))
    repository = PublishedRepository({A.url: b"abc"}, locations={A.url: (location,)})
    verifier = IndependentPublicVerifier(repository.registry, repository.transfer, staging_parent=tmp_path)
    report = verifier.verify(verifier.plan(PublicVerificationRequest(snapshot)))
    assert report.publicly_restored is None
    assert codes(report.sources[0].diagnostics) == {ErrorCode.PRIVACY_RESTRICTION}
    assert not repository.requests
    assert b"secret" not in dumps_public_verification(report)


def test_ephemeral_anonymous_locator_never_appears_in_report(tmp_path):
    source = Source("url", url=A.url, metadata={"title": "Internal sample name"})
    snapshot = definition(fixed("input", b"abc", source))
    locator = TransportLocation("https://example.org/a?token=one-operation", "validator-private")
    repository = PublishedRepository({A.url: b"abc"}, locations={A.url: (locator,)})
    verifier = IndependentPublicVerifier(repository.registry, repository.transfer, staging_parent=tmp_path)
    plan = verifier.plan(PublicVerificationRequest(snapshot))
    with pytest.raises(OperationError, match="altered"):
        verifier.verify(replace(plan, targets=()))
    report = verifier.verify(plan)
    assert report.publicly_restored is True
    wire = dumps_public_verification(report)
    assert b"one-operation" not in wire
    assert b"validator-private" not in wire
    assert b"Internal sample name" not in wire


def test_transfer_without_independently_staged_bytes_is_inconclusive(tmp_path):
    snapshot = definition(fixed("input", b"abc", A))
    repository = PublishedRepository({A.url: b"abc"}, fabricate=True)
    verifier = IndependentPublicVerifier(repository.registry, repository.transfer, staging_parent=tmp_path)
    report = verifier.verify(verifier.plan(PublicVerificationRequest(snapshot)))
    assert report.publicly_restored is None
    assert report.sources[0].status is SourceRestorationStatus.UNKNOWN
    assert report.received_bytes == 3


def test_publish_reviews_redaction_and_preserves_content_lineage_and_dataset(tmp_path):
    item = fixed("input", b"exact", LOCAL)
    old = definition(
        item,
        bindings=(Binding("private-group", "GenericGroup", (Child("member", item.id),), label="Internal label"),),
        selections=(Selection("Internal selection", ("input",)),),
        metadata=SnapshotMetadata(
            title="Private dataset", description="Confidential", citations=(Citation("Unpublished study"),)
        ),
        imports=(ImportRecord(
            digest("snapshot", {"other": "{}"}),
            (ImportedInput("former-input", item.id),),
            "https://example.org/origin",
        ),),
    )
    public = Source("zenodo", "1234", "original", "public.dat", metadata={
        "file_format": "binary", "title": "Internal archive name",
    }, checksums={"md5": hashlib.md5(b"exact", usedforsecurity=False).hexdigest()})
    repository = PublishedRepository({"public.dat": b"exact"})
    publisher = SourcePublisher(repository.registry, repository.transfer, staging_parent=tmp_path)
    assert isinstance(publisher, Publisher)
    request = PublicationRequest(old, (SourceRebinding(item.id, (public,)),), redact_metadata_fields=(
        "metadata.title", "description", "citations", "source.metadata.title", "bindings.label",
        "inputs.path", "selections", "imports", "requests.keys",
    ))
    original = dumps_snapshot(old)
    plan = publisher.plan(request, policy=POLICY)
    assert plan.expected_download_bytes == 5
    assert not plan.diagnostics
    assert [row.field for row in plan.changes] == ["sources", "path"]
    targets = publisher.verification_targets(plan)
    assert targets[0].source.distribution == "original"
    assert targets[0].source.member == "public.dat"
    assert targets[0].expected == item.content
    assert targets[0].status is SourceRestorationStatus.NOT_CHECKED
    preview = publisher.preview(plan)
    assert preview is not None
    assert preview.metadata == SnapshotMetadata()
    assert preview.bindings[0].label is None
    assert preview.inputs[0].path == "inputs/000001"
    assert preview.selections == ()
    assert preview.imports == ()
    assert preview.requests[0].key == "request-000001"
    assert preview.inputs[0].sources[0].metadata == {"file_format": "binary"}
    assert repository.located == repository.requests == []

    result = publisher.publish(plan, policy=POLICY)
    assert result.snapshot == preview
    assert result.sources[0].status is SourceRestorationStatus.VERIFIED
    assert result.snapshot.snapshot_id != old.snapshot_id
    assert result.snapshot.dataset_id == old.dataset_id
    assert result.snapshot.inputs[0].id == item.id
    assert result.snapshot.inputs[0].content == item.content
    assert dumps_snapshot(old) == original
    assert not tuple(tmp_path.iterdir())


def test_batch_publish_refuses_changed_bytes_and_preserves_review_scope(tmp_path):
    snapshot = definition(fixed("a", b"abc", LOCAL), fixed("b", b"def", LOCAL))
    repository = PublishedRepository({A.url: b"abc", B.url: b"uvw"})
    publisher = SourcePublisher(repository.registry, repository.transfer, staging_parent=tmp_path)
    request = PublicationRequest(snapshot, (SourceRebinding("a", (A,)), SourceRebinding("b", (B,))))
    plan = publisher.plan(request, policy=POLICY)
    assert plan.expected_download_bytes == 6
    rejected = publisher.publish(plan, policy=POLICY)
    assert rejected.snapshot is None
    assert [row.status for row in rejected.sources] == [
        SourceRestorationStatus.VERIFIED, SourceRestorationStatus.MISMATCH,
    ]

    scope = InputScope(False, (Selector(SelectorKind.LOGICAL_INPUT, "a"),))
    out_of_scope = publisher.plan(replace(request, scope=scope), policy=POLICY)
    assert codes(out_of_scope.diagnostics) == {ErrorCode.TARGET_NOT_FOUND}
    proposal = replace(request, rebindings=request.rebindings[:1], scope=scope)
    approved = publisher.publish(publisher.plan(proposal, policy=POLICY), policy=POLICY)
    assert approved.snapshot.inputs[0].sources == (A,)
    assert approved.snapshot.inputs[1].sources == (LOCAL,)
    assert approved.snapshot.inputs[0].path == snapshot.inputs[0].path
    assert approved.snapshot.dataset_id == snapshot.dataset_id
    assert not tuple(tmp_path.iterdir())


@pytest.mark.parametrize("source, code", [
    (Source("url", url=A.url, checksums={"sha256": "0" * 64}), ErrorCode.CONTENT_MISMATCH),
    (LOCAL, ErrorCode.INVALID_ARGUMENT),
])
def test_publish_blocks_incompatible_declared_source_before_network(tmp_path, source, code):
    snapshot = definition(fixed("a", b"abc", LOCAL))
    repository = PublishedRepository({A.url: b"abc"})
    publisher = SourcePublisher(repository.registry, repository.transfer, staging_parent=tmp_path)
    request = PublicationRequest(snapshot, (SourceRebinding("a", (source,)),))
    plan = publisher.plan(request, policy=POLICY)
    assert codes(plan.diagnostics) == {code}
    assert publisher.preview(plan) is None
    assert publisher.publish(plan, policy=POLICY).snapshot is None
    assert not repository.located
    assert not repository.requests


def test_publish_rejects_unknown_redaction_and_altered_plan(tmp_path):
    snapshot = definition(fixed("a", b"abc", LOCAL))
    repository = PublishedRepository({A.url: b"abc"})
    publisher = SourcePublisher(repository.registry, repository.transfer, staging_parent=tmp_path)
    request = PublicationRequest(snapshot, (SourceRebinding("a", (A,)),))
    forbidden = publisher.plan(replace(request, redact_metadata_fields=("bindings.sample_key",)), policy=POLICY)
    assert codes(forbidden.diagnostics) == {ErrorCode.INVALID_ARGUMENT}
    plan = publisher.plan(request, policy=POLICY)
    denied = publisher.publish(replace(plan, expected_download_bytes=0), policy=POLICY)
    assert codes(denied.diagnostics) == {ErrorCode.APPROVAL_MISMATCH}
    assert not repository.located
    assert not repository.requests


def test_different_gzip_bytes_do_not_restore_identical_uncompressed_data(tmp_path):
    plain = b"ACGGT"
    expected = gzip.compress(plain, mtime=100)
    published = gzip.compress(plain, mtime=200)
    assert len(published) == len(expected)
    assert gzip.decompress(published) == gzip.decompress(expected)
    snapshot = definition(fixed("input", expected, A))
    repository = PublishedRepository({A.url: published})
    verifier = IndependentPublicVerifier(repository.registry, repository.transfer, staging_parent=tmp_path)
    report = verifier.verify(verifier.plan(PublicVerificationRequest(snapshot)))
    assert report.sources[0].status is SourceRestorationStatus.MISMATCH
    assert report.publicly_restored is False
    assert report.received_bytes == len(published)


def test_public_staging_failure_has_machine_readable_diagnostic(tmp_path):
    snapshot = definition(fixed("input", b"abc", A))
    repository = PublishedRepository({A.url: b"abc"})
    checker = IndependentPublicVerifier(repository.registry, repository.transfer, staging_parent=tmp_path / "absent")
    report = checker.verify(checker.plan(PublicVerificationRequest(snapshot)))
    assert report.publicly_restored is None
    assert report.received_bytes == 0
    assert codes(report.sources[0].diagnostics) == {ErrorCode.IO_ERROR}
    assert not repository.located
    assert not repository.requests


def test_bad_source_is_reported_separately_when_another_independent_source_verifies(tmp_path):
    snapshot = definition(fixed("input", b"abc", A, B))
    repository = PublishedRepository({A.url: b"xyz", B.url: b"abc"})
    checker = IndependentPublicVerifier(repository.registry, repository.transfer, staging_parent=tmp_path)
    report = checker.verify(checker.plan(PublicVerificationRequest(snapshot)))
    assert report.publicly_restored is True
    assert report.contents[0].publicly_restored is True
    assert [row.status for row in report.sources] == [
        SourceRestorationStatus.MISMATCH, SourceRestorationStatus.VERIFIED,
    ]
    assert report.received_bytes == 6
    assert len(repository.requests) == 2
    assert not tuple(tmp_path.iterdir())


def test_strict_public_execution_enforces_approved_staging_and_transfer_after_replan(tmp_path):
    approved_staging = tmp_path / "approved-root"
    other_staging = tmp_path / "other-root"
    approved_staging.mkdir()
    other_staging.mkdir()
    snapshot = definition(fixed("input", b"abc", A))
    repository = PublishedRepository({A.url: b"abc"}, retry=(A.url,))
    stored = create_autospec(Storage, instance=True, spec_set=True)
    checker = IndependentPublicVerifier(repository.registry, repository.transfer, staging_parent=other_staging)
    planner = ResolutionPlanner(repository.registry, stored, staging_root=approved_staging)
    executor = SyncExecutor(planner, repository.transfer, public_verifier=checker)
    request = PlanRequest(
        PlanOperation.PUBLIC_VERIFY, ExecutionPolicy(concurrency=1, max_download_bytes=3), snapshot=snapshot,
    )
    plan = planner.plan(request)
    approved = StrictApproval().issue(plan, limits=ApprovalLimits(max_download_bytes=3, max_temporary_bytes=3))
    increased = replace(request, policy=replace(request.policy, max_download_bytes=10))
    result = executor.execute(planner.plan(increased), approval=approved)
    assert result.completeness.public_restorability is CompletenessStatus.UNKNOWN
    assert result.received_bytes == 1
    assert not stored.mock_calls
    assert len(repository.requests) == 1
    scope = next(item for item in plan.semantics.write_scopes if item.purpose is WritePurpose.STAGING)
    stage = repository.requests[0].staging_path
    assert scope.root == approved_staging
    assert scope.permits(stage)
    assert not stage.exists()
    assert not tuple(other_staging.iterdir())
    policy = repository.transfer.acquire.call_args.kwargs["policy"]
    assert policy.max_download_bytes == 3
    assert policy.concurrency == 1
