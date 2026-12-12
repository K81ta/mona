"""Exercise Wave 2A ports together with real files and local HTTP."""

from __future__ import annotations

import multiprocessing
import socket
import threading
from collections import Counter
from contextlib import contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from mona.contracts.common import (
    ExecutionPolicy,
    InputSet,
    ProjectFiles,
    WritePurpose,
    WriteScope,
)
from mona.contracts.diagnostics import ErrorCode, OperationError
from mona.contracts.sources import (
    ChecksumEvidence,
    DistributionEvidence,
    EvidenceBasis,
    TransportLocation,
)
from mona.contracts.storage import (
    InventoryRequest,
    LocatedContent,
    LookupStatus,
    MaterializationRequest,
    PlacementAction,
    PlacementConstraints,
    PoolUpdate,
    ProjectMutation,
    RediscoveryRequest,
    RegistrationRequest,
    SharedPoolSpec,
    StorageTier,
    StoreQuery,
    TransferRequest,
    TransferStatus,
)
from mona.core.canonical import digest
from mona.core.intent import Intent
from mona.core.models import BsdChecksum, Content, LogicalInput, Source
from mona.core.snapshot import RequestResolution, Snapshot, read_snapshot
from mona.core.state import Availability, Ownership, PlacementMethod, Verification
from mona.storage.budget import OperationBudget
from mona.storage.cache import PrivateCache
from mona.storage.external import ExternalRegistry
from mona.storage.service import StorageService


@pytest.fixture
def local_origin():
    payloads: dict[str, bytes] = {}
    requests: Counter[str] = Counter()
    slow_response = threading.Event()
    unblock_response = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests[self.path] += 1
            if self.path == "/slow":
                slow_response.set()
                assert unblock_response.wait(timeout=10)
            body = payloads.get(self.path)
            if body is None:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        runner = threading.Thread(target=server.serve_forever)
        runner.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", payloads, requests, slow_response, unblock_response
        finally:
            unblock_response.set()
            server.shutdown()
            runner.join()


def _request(key, body, stage, *, origin=None, path=None):
    source = Source("url", url=f"https://datasets.example.org/{key}")
    locators = (TransportLocation(f"{origin}{path or '/' + key}"),) if origin else ()
    return TransferRequest(key, source, locators, stage, Content.from_bytes(body))


def _snapshot(*inputs: LogicalInput) -> Snapshot:
    return Snapshot(
        inputs,
        (RequestResolution("inputs", digest("request", {}), tuple(item.id for item in inputs)),),
        Intent().fingerprint,
    )


def _seed(cache, body):
    content = Content.from_bytes(body)
    with cache.writer(StoreQuery("seed", content)) as writer:
        writer.staging_path.write_bytes(body)
        return writer.commit(content)


def _placement(service, snapshot, files, *, policy, restore_released=False):
    request = MaterializationRequest(
        InputSet(snapshot.inputs),
        files.root,
        snapshot.snapshot_id,
        requested_method=PlacementMethod.COPY,
        restore_released=restore_released,
        project=files,
    )
    plan = service.materializer.plan(request, policy=policy)
    constraints = PlacementConstraints((request.write_scope,))
    return service.materializer.materialize(plan, policy=policy, constraints=constraints)


def test_budget_preflight_reuses_workspace_cache_pool_and_duplicate_content(tmp_path, local_origin):
    origin, payloads, calls, *_ = local_origin
    bodies = {key: key.encode() * size for key, size in zip("abcdefg", (100, 200, 300, 400, 500, 600, 500))}
    bodies["g"] = bodies["e"]
    payloads.update({"/d": bodies["d"], "/e": bodies["e"]})

    cache = PrivateCache(tmp_path / "cache")
    _seed(cache, bodies["b"])
    _seed(cache, bodies["f"])
    project = tmp_path / "project"
    project.mkdir()
    (project / "existing.bin").write_bytes(bodies["a"])
    snapshot = _snapshot(LogicalInput("a", "existing.bin", (Source("local"),), Content.from_bytes(bodies["a"])))

    shared = tmp_path / "shared"
    shared.mkdir()
    pooled_file = shared / "stored.bin"
    pooled_file.write_bytes(bodies["c"])
    pool = SharedPoolSpec("test-pool", shared, shared / "index.json")
    service = StorageService(
        cache=cache, pools=(pool,), workspace_sources=((ProjectFiles(project), snapshot),)
    )
    pooled = LocatedContent(pooled_file, StorageTier.REGISTERED, LookupStatus.NEEDS_VERIFICATION,
                            Content.from_bytes(bodies["c"]))
    service.pool_admin.apply_update(service.pool_admin.plan_update(PoolUpdate(pool, (pooled,))))

    requests = tuple(
        _request(key, body, tmp_path / f"{key}.part", origin=origin, path="/e" if key == "g" else None)
        for key, body in bodies.items()
    )
    rejected_budget = OperationBudget(899)
    rejected = service.acquire_into_store(
        requests, policy=ExecutionPolicy(max_download_bytes=899, concurrency=1), budget=rejected_budget
    )
    assert not calls
    assert rejected_budget.consumed_bytes == 0
    assert [item.result.status for item in rejected] == [
        TransferStatus.COMPLETE, TransferStatus.COMPLETE, TransferStatus.COMPLETE,
        TransferStatus.FAILED, TransferStatus.FAILED, TransferStatus.COMPLETE, TransferStatus.FAILED,
    ]
    for key in (3, 4, 6):
        assert rejected[key].result.diagnostics[0].code is ErrorCode.BUDGET_EXCEEDED

    budget = OperationBudget(900)
    acquired = service.acquire_into_store(
        requests, policy=ExecutionPolicy(max_download_bytes=900, concurrency=2), budget=budget
    )
    assert [item.result.key for item in acquired] == list("abcdefg")
    assert all(item.result.status is TransferStatus.COMPLETE for item in acquired)
    assert [item.location.tier for item in acquired] == [
        StorageTier.WORKSPACE, StorageTier.PRIVATE_CACHE, StorageTier.SHARED_POOL,
        StorageTier.PRIVATE_CACHE, StorageTier.PRIVATE_CACHE, StorageTier.PRIVATE_CACHE,
        StorageTier.PRIVATE_CACHE,
    ]
    assert acquired[4].location == acquired[6].location
    assert budget.consumed_bytes == sum(item.result.received_bytes for item in acquired) == 900
    assert calls == {"/d": 1, "/e": 1}
    assert all(item.location.path.read_bytes() == bodies[item.result.key] for item in acquired)


def test_offline_cache_hit_can_materialize_but_missing_bytes_never_open_network(tmp_path, monkeypatch):
    cache = PrivateCache(tmp_path / "cache")
    existing = b"content already in the store"
    location = _seed(cache, existing)
    service = StorageService(cache=cache)
    source = "http://127.0.0.1:9"
    requests = (
        _request("present", existing, tmp_path / "present", origin=source),
        _request("missing", b"not stored anywhere", tmp_path / "missing", origin=source),
    )

    def unexpected_network(*args, **kwargs):
        pytest.fail("An offline operation attempted to use the network")

    monkeypatch.setattr(socket, "getaddrinfo", unexpected_network)
    monkeypatch.setattr(socket.socket, "connect", unexpected_network)
    monkeypatch.setattr(socket.socket, "connect_ex", unexpected_network)

    policy = ExecutionPolicy(offline=True, max_download_bytes=0)
    budget = OperationBudget(0)
    available, missing = service.acquire_into_store(requests, policy=policy, budget=budget)
    assert available.location == location
    assert missing.location is None
    assert missing.result.diagnostics[0].code is ErrorCode.OFFLINE
    assert budget.consumed_bytes == 0

    project = tmp_path / "offline"
    project.mkdir()
    files = ProjectFiles(project)
    snapshot = _snapshot(LogicalInput("present", "reads.bin", (requests[0].source,), requests[0].expected))
    assert _placement(service, snapshot, files, policy=policy).complete
    assert service.workspace.inspect(files, snapshot, verify=True).entries[0].verification is Verification.VERIFIED
    assert (project / "reads.bin").read_bytes() == existing
    assert not (tmp_path / "missing").exists()


def _process_acquire(cache_root, stage, origin, start, started, entering_writer, results):
    class ObservedCache(PrivateCache):
        @contextmanager
        def writer(self, query):
            entering_writer.set()
            with super().writer(query) as writer:
                yield writer

    request = _request("data", b"shared across processes", stage, origin=origin, path="/slow")
    service = StorageService(cache=ObservedCache(cache_root))
    budget = OperationBudget(request.expected.size)
    started.set()
    if not start.wait(timeout=10):
        raise RuntimeError("No start signal")
    acquired, = service.acquire_into_store((request,), policy=ExecutionPolicy(), budget=budget)
    diagnostics = [diagnostic.to_dict() for diagnostic in acquired.result.diagnostics]
    results.put((acquired.result.status, acquired.location, budget.consumed_bytes, diagnostics))


def test_concurrent_acquisition_publishes_once_across_processes(tmp_path, local_origin):
    origin, payloads, calls, slow_started, unblock = local_origin
    payloads["/slow"] = b"shared across processes"
    context = multiprocessing.get_context("spawn")
    results = context.Queue()
    start = context.Event()
    ready = [context.Event() for _ in range(2)]
    entering = [context.Event() for _ in range(2)]
    processes = [
        context.Process(target=_process_acquire, args=(
            tmp_path / "cache", tmp_path / f"stage-{index}", origin, start, event, entering[index], results,
        ))
        for index, event in enumerate(ready)
    ]
    for process in processes:
        process.start()
    try:
        assert all(event.wait(timeout=10) for event in ready)
        start.set()
        assert slow_started.wait(timeout=10)
        assert all(event.wait(timeout=10) for event in entering)
        assert not PrivateCache(tmp_path / "cache").find((
            StoreQuery("data", Content.from_bytes(payloads["/slow"])),
        ))[0].locations
        unblock.set()
        outcomes = [results.get(timeout=10) for _ in processes]
        for process in processes:
            process.join(timeout=10)
        assert [process.exitcode for process in processes] == [0, 0]
    finally:
        unblock.set()
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(timeout=10)
        results.close()

    assert {status for status, _, _, _ in outcomes} == {TransferStatus.COMPLETE}, outcomes
    assert outcomes[0][1] == outcomes[1][1]
    assert outcomes[0][1].path.read_bytes() == payloads["/slow"]
    assert sorted(received for _, _, received, _ in outcomes) == [0, len(payloads["/slow"])]
    assert calls == {"/slow": 1}


@pytest.mark.parametrize("cache_enabled", [True, False])
def test_staged_acquisition_is_scoped_to_its_materializer(tmp_path, local_origin, cache_enabled):
    origin, payloads, calls, *_ = local_origin
    payloads["/file"] = body = b"temporary materialization source"
    cache = PrivateCache(tmp_path / "cache", enabled=cache_enabled, read_only=True)
    service = StorageService(cache=cache)
    stage = tmp_path / "operation"
    stage.mkdir()
    request = _request("file", body, stage / "data", origin=origin)
    policy = ExecutionPolicy()
    budget = OperationBudget(len(body))
    with pytest.raises(OperationError) as rejected:
        service.acquire_into_store((request,), policy=policy, budget=budget)
    assert rejected.value.diagnostic.code is ErrorCode.APPROVAL_MISMATCH
    assert not calls

    scope = WriteScope(stage, ("data",), purpose=WritePurpose.STAGING)
    acquired = service.acquire_into_store((request,), policy=policy, budget=budget, staging_scope=scope)
    assert acquired[0].location.tier is StorageTier.STAGING
    assert calls == {"/file": 1}
    assert not cache.root.exists()

    query = (StoreQuery(request.key, request.expected),)
    assert not service.find(query, policy=policy)[0].locations
    operation = service.with_staged(acquired)
    assert operation.find(query, policy=policy)[0].locations == (acquired[0].location,)
    files = ProjectFiles(tmp_path / "project")
    files.root.mkdir()
    snapshot = _snapshot(LogicalInput("file", "input.bin", (request.source,), request.expected))
    assert _placement(operation, snapshot, files, policy=policy).complete
    assert (files.root / "input.bin").read_bytes() == body


def test_inventory_registration_and_release_revalidate_durable_copies(tmp_path):
    body = b"irreplaceable local bytes"
    source = tmp_path / "incoming"
    source.mkdir()
    external = source / "observed.bin"
    external.write_bytes(body)
    files = ProjectFiles(tmp_path / "project", snapshot="frozen.mona.json")
    files.root.mkdir()
    snapshot = _snapshot(LogicalInput("external", "data/input.bin", (Source("local"),), Content.from_bytes(body)))
    service = StorageService(
        cache=PrivateCache(tmp_path / "cache", enabled=False),
        registrations=ExternalRegistry(tmp_path / "registry.sqlite"),
        workspace_sources=((files, snapshot),),
    )
    inventory = service.inventory(InventoryRequest(source))
    assert inventory == service.inventory(InventoryRequest(source, ("observed.bin",)))
    registered, = service.register(RegistrationRequest(source, inventory))
    assert registered.path.read_bytes() == body

    assert service.transaction.revision(files).snapshot_sha256 is None
    with service.transaction.begin(files, expected=service.transaction.revision(files)) as session:
        session.stage(ProjectMutation(snapshot=snapshot))
        revision = session.commit()
    assert service.transaction.recover(files).revision == revision

    policy = ExecutionPolicy(offline=True)
    assert _placement(service, snapshot, files, policy=policy).complete
    placed = files.root / "data" / "input.bin"
    state = service.workspace.inspect(files, snapshot, verify=True)
    assert state.entries[0].ownership is Ownership.MONA
    plan = service.workspace.plan_release(files, snapshot, ("external",))
    assert plan.releasable == ("external",)

    external.write_bytes(b"x" * len(body))
    strict = service.verify(registered, expected=snapshot.inputs[0].content)
    assert strict.verification is Verification.MISMATCH
    with pytest.raises(OperationError):
        service.workspace.release(plan)
    assert placed.read_bytes() == body

    external.write_bytes(body)
    moved = source / "moved.bin"
    external.rename(moved)
    recovered = service.rediscover(
        RediscoveryRequest((snapshot.inputs[0].content,), files=(moved,)), policy=policy
    )
    found = next(location for location in recovered if location.path == moved)
    assert service.verify(found, expected=snapshot.inputs[0].content).verification is Verification.VERIFIED
    assert not external.exists()

    service.register(RegistrationRequest(source, service.inventory(InventoryRequest(source))))
    released = service.workspace.plan_release(files, snapshot, ("external",))
    assert released.releasable == ("external",)
    state = service.workspace.release(released)
    assert state.entries[0].released
    assert state.entries[0].availability is Availability.MISSING
    assert not placed.exists()
    assert read_snapshot(files.root / files.snapshot) == snapshot

    added_body = b"an unrelated input"
    (source / "new.bin").write_bytes(added_body)
    service.register(RegistrationRequest(source, service.inventory(InventoryRequest(source))))
    extended = _snapshot(
        *snapshot.inputs,
        LogicalInput("unrelated", "data/other.bin", (Source("local"),), Content.from_bytes(added_body)),
    )
    with service.transaction.begin(files, expected=revision) as session:
        session.stage(ProjectMutation(snapshot=extended))
        session.commit()
    normal = _placement(service, extended, files, policy=policy)
    assert normal.complete
    assert {row.logical_input_id: row.action for row in normal.placements} == {
        "external": PlacementAction.SKIP_RELEASED, "unrelated": PlacementAction.INSTALL,
    }
    assert (files.root / "data" / "other.bin").read_bytes() == added_body
    assert not placed.exists()
    assert _placement(service, extended, files, policy=policy, restore_released=True).complete
    assert placed.read_bytes() == body


def test_public_only_transfer_cannot_use_private_content(tmp_path):
    cache = PrivateCache(tmp_path / "cache")
    body = b"private duplicate"
    _seed(cache, body)
    service = StorageService(cache=cache)
    request = replace(_request("file", body, tmp_path / "public-stage"), public_only=True)
    budget = OperationBudget(0)
    acquired, = service.acquire_into_store((request,), policy=ExecutionPolicy(offline=True), budget=budget)
    assert acquired.location is None
    assert acquired.result.status is TransferStatus.FAILED
    assert acquired.result.diagnostics[0].code is ErrorCode.OFFLINE


def test_historical_checksum_does_not_select_the_content_at_a_mutable_url(tmp_path, local_origin):
    origin, payloads, calls, *_ = local_origin
    cache = PrivateCache(tmp_path / "cache")
    service = StorageService(cache=cache)
    payloads["/latest"] = old = b"old bytes"
    source = Source("url", url="https://datasets.example.org/latest")
    request = TransferRequest(
        "current", source, (TransportLocation(f"{origin}/latest"),), tmp_path / "staging",
    )
    policy = ExecutionPolicy()
    first, = service.acquire_into_store((request,), policy=policy, budget=OperationBudget())
    assert first.result.content == Content.from_bytes(old)

    payloads["/latest"] = current = b"new bytes"
    historic = DistributionEvidence(checksums=(ChecksumEvidence(
        "sha256", first.result.content.sha256, EvidenceBasis.HISTORICAL_RECORD,
    ),))
    second, = service.acquire_into_store(
        (replace(request, evidence=historic),), policy=policy, budget=OperationBudget()
    )
    assert second.result.content == Content.from_bytes(current)
    assert second.location.path.read_bytes() == current

    fresh = ChecksumEvidence("sha256", second.result.content.sha256, EvidenceBasis.CURRENT_UPSTREAM)
    with_fresh = replace(historic, size=len(current), checksums=(*historic.checksums, fresh))
    reused, = service.acquire_into_store(
        (replace(request, evidence=with_fresh),), policy=policy, budget=OperationBudget(0)
    )
    assert reused.location == second.location
    assert reused.result.received_bytes == 0

    fixed, = service.acquire_into_store(
        (replace(request, expected=first.result.content),),
        policy=ExecutionPolicy(offline=True), budget=OperationBudget(0),
    )
    assert fixed.result.received_bytes == 0
    assert fixed.location.path.read_bytes() == old
    assert calls == {"/latest": 2}


@pytest.mark.parametrize("algorithm", ["md5", "bsd"])
def test_duplicate_fixed_pin_retains_independent_checksum_outcomes(tmp_path, local_origin, algorithm):
    origin, payloads, calls, *_ = local_origin
    payloads["/file"] = body = b"B"
    cache = PrivateCache(tmp_path / "cache")
    service = StorageService(cache=cache)
    good = _request("file", body, tmp_path / "good", origin=origin)
    bad_evidence = {"checksums": {"md5": "f" * 32}} if algorithm == "md5" else {"bsd_checksum": BsdChecksum(65, 1)}
    bad = replace(
        good, key="bad", staging_path=tmp_path / "bad", source=replace(good.source, **bad_evidence),
    )
    good = replace(good, source=replace(good.source, checksums={"sha256": good.expected.sha256}))
    budget = OperationBudget(len(body))
    rejected, accepted = service.acquire_into_store(
        (bad, good), policy=ExecutionPolicy(), budget=budget
    )
    assert rejected.result.diagnostics[0].code is ErrorCode.CONTENT_MISMATCH
    assert rejected.result.source == bad.source
    assert rejected.location is None
    assert accepted.result.source == good.source
    assert accepted.location.path.read_bytes() == body
    assert budget.consumed_bytes == len(body)
    assert calls == {"/file": 1}


def test_same_digest_distinct_sizes_do_not_share_a_result_or_reenter_lock(tmp_path, local_origin):
    origin, payloads, _, *_ = local_origin
    payloads["/file"] = body = b"fixed content"
    service = StorageService(cache=PrivateCache(tmp_path / "cache"))
    good = _request("file", body, tmp_path / "good", origin=origin)
    bad = replace(good, key="bad", expected=Content(good.expected.sha256, len(body) - 1))
    rejected, accepted = service.acquire_into_store(
        (bad, good), policy=ExecutionPolicy(concurrency=2), budget=OperationBudget()
    )
    assert rejected.result.status is TransferStatus.FAILED
    assert rejected.location is None
    assert accepted.result.content == good.expected
    assert accepted.location.path.read_bytes() == body


def test_cache_writer_io_failure_does_not_cancel_another_acquisition(tmp_path, local_origin):
    origin, payloads, calls, *_ = local_origin
    payloads["/good"] = good_bytes = b"independent transfer"

    class CacheWithDeniedEntry(PrivateCache):
        @contextmanager
        def writer(self, query):
            if query.key == "denied":
                raise PermissionError("Synthetic cache writer failure")
            with super().writer(query) as writer:
                yield writer

    service = StorageService(cache=CacheWithDeniedEntry(tmp_path / "cache"))
    batch = (
        _request("denied", b"cannot write the corresponding cache stage", tmp_path / "denied", origin=origin),
        _request("good", good_bytes, tmp_path / "good", origin=origin),
    )
    failed, completed = service.acquire_into_store(batch, policy=ExecutionPolicy(), budget=OperationBudget())
    assert failed.result.status is TransferStatus.FAILED
    assert failed.result.diagnostics[0].code is ErrorCode.PERMISSION_DENIED
    assert failed.location is None
    assert completed.location.path.read_bytes() == good_bytes
    assert calls == {"/good": 1}


def test_invalid_checksums_for_all_group_members_leave_no_cache_entry(tmp_path, local_origin):
    origin, payloads, calls, *_ = local_origin
    payloads["/shared"] = body = b"no member authorizes publication"
    cache = PrivateCache(tmp_path / "cache")
    service = StorageService(cache=cache)
    request = _request("shared", body, tmp_path / "stage", origin=origin)
    first = replace(request, source=replace(request.source, checksums={"md5": "9" * 32}))
    second = replace(
        request, key="other", staging_path=tmp_path / "other",
        source=replace(request.source, checksums={"sha1": "f" * 40}),
    )
    outcomes = service.acquire_into_store(
        (first, second), policy=ExecutionPolicy(), budget=OperationBudget(len(body))
    )
    assert all(item.location is None for item in outcomes)
    assert all(item.result.diagnostics[0].code is ErrorCode.CONTENT_MISMATCH for item in outcomes)
    assert not cache.find((StoreQuery("shared", request.expected),))[0].locations
    assert calls == {"/shared": 1}
