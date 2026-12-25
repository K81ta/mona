"""In-process provider and storage ports for end-to-end resolution tests."""

from __future__ import annotations

import hashlib
import shutil
from dataclasses import replace

from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError
from mona.contracts.sources import (
    Distribution,
    DistributionEvidence,
    DistributionSet,
    ResolutionStatus,
    TransportLocation,
    UpstreamObservation,
    UpstreamStatus,
)
from mona.contracts.storage import (
    FileInventory,
    FileVerification,
    InventoryEntry,
    LocatedContent,
    LookupStatus,
    MaterializationPlan,
    MaterializationResult,
    Placement,
    PlacementAction,
    StorageTier,
    StoreLookup,
    TransferResult,
    TransferStatus,
)
from mona.core.canonical import digest
from mona.core.models import Content
from mona.core.state import Availability, PlacementMethod, Verification
from mona.storage.transfer import evidence_from_pin, verify_staged_requests


def bytes_content(data: bytes) -> Content:
    return Content(hashlib.sha256(data).hexdigest(), len(data))


class MemoryProvider:
    def __init__(self, name, distributions, objects):
        self.name = name
        self.distributions = distributions
        self.objects = objects
        self.resolve_calls = []
        self.inspect_calls = []
        self.locate_calls = []

    def resolve(self, request, *, policy):
        assert not policy.offline
        self.resolve_calls.append(request.key)
        return self.distributions.get(request.key, DistributionSet(request.key, ResolutionStatus.UNKNOWN, ()))

    def inspect(self, sources, *, policy):
        assert not policy.offline
        self.inspect_calls.append(sources)
        return tuple(UpstreamObservation(
            source, UpstreamStatus.AVAILABLE,
            Distribution(source, DistributionEvidence(size=len(self.objects[source]))),
        ) if source in self.objects else UpstreamObservation(source, UpstreamStatus.DISTRIBUTION_REMOVED)
                     for source in sources)

    def locate(self, source, *, policy, public_only=False):
        assert not policy.offline
        self.locate_calls.append(source)
        if source in self.objects:
            return (TransportLocation(f"https://transport.example/{len(self.locate_calls)}"),)
        return ()

    def search(self, query, *, policy):
        raise AssertionError("Search is outside the resolution tests")


class MemoryProviders:
    def __init__(self, *providers):
        self.providers = {provider.name: provider for provider in providers}

    def names(self):
        return tuple(sorted(self.providers))

    def get(self, provider):
        if provider not in self.providers:
            raise OperationError(Diagnostic(ErrorCode.UNSUPPORTED_PROVIDER, "Provider is unavailable"))
        return self.providers[provider]


class MemoryStorage:
    evidence_from_pin = staticmethod(evidence_from_pin)
    verify_evidence = staticmethod(verify_staged_requests)

    def __init__(self):
        self.locations = {}
        self.evidence = {}
        self.find_calls = []
        self.verify_calls = []

    def add(self, path, data, tier=StorageTier.PRIVATE_CACHE, *, status=LookupStatus.VERIFIED_RECORD):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        location = LocatedContent(path, tier, status, bytes_content(data))
        self.locations[path] = location
        self.evidence[path] = {name: hashlib.new(name, data).hexdigest() for name in ("sha256", "md5")}
        return location

    def find(self, queries, *, policy):
        self.find_calls.append(queries)
        return tuple(StoreLookup(query.key, tuple(
            location for path, location in self.locations.items()
            if path.is_file()
            and (policy.use_private_cache or location.tier is not StorageTier.PRIVATE_CACHE)
            and (policy.use_shared_pools or location.tier is not StorageTier.SHARED_POOL)
            and (
                query.content is not None and query.content == location.content
                or query.evidence is not None
                and (query.evidence.size is None or query.evidence.size == location.content.size)
                and query.evidence.checksums
            and all(checksum.checksum == self.evidence.get(path, {}).get(checksum.algorithm)
                        for checksum in query.evidence.checksums)
            )
        )) for query in queries)

    def verify(self, location, *, expected):
        self.verify_calls.append(location)
        if not location.path.is_file():
            return FileVerification(expected, Availability.MISSING, Verification.NOT_CHECKED)
        measured = bytes_content(location.path.read_bytes())
        return FileVerification(
            expected, Availability.AVAILABLE,
            Verification.VERIFIED if expected == measured else Verification.MISMATCH, measured,
        )

    def inventory(self, request):
        entries = tuple(InventoryEntry(path, bytes_content((request.root / path).read_bytes()))
                        for path in request.paths if (request.root / path).is_file())
        return FileInventory(digest("inventory", [entry.path for entry in entries]), entries)

    def register(self, request):
        return tuple(self.add(request.root / entry.path, (request.root / entry.path).read_bytes(),
                              StorageTier.REGISTERED) for entry in request.inventory.entries)

    def rediscover(self, request, *, policy):
        raise AssertionError("Rediscovery is outside the resolution tests")


class MemoryTransfer:
    def __init__(self, objects):
        self.objects = objects
        self.calls = []

    def acquire(self, requests, *, policy, budget):
        assert policy.body_download_allowed
        results = []
        for request in requests:
            self.calls.append(request)
            data = self.objects[request.source]
            observed = bytes_content(data)
            size = request.expected.size if request.expected is not None else request.evidence.size
            before = budget.consumed_bytes
            try:
                with budget.reserve(size) as reservation:
                    reservation.consume(len(data))
            except OperationError as exc:
                results.append(TransferResult(
                    request.key, request.source, TransferStatus.FAILED, budget.consumed_bytes - before,
                    diagnostics=(exc.diagnostic,),
                ))
                continue
            if (request.expected is not None and request.expected != observed) or any(
                hashlib.new(checksum.algorithm, data).hexdigest() != checksum.checksum
                for checksum in request.evidence.checksums
            ):
                results.append(TransferResult(
                    request.key, request.source, TransferStatus.FAILED, len(data),
                    diagnostics=(Diagnostic(ErrorCode.CONTENT_MISMATCH, "Transferred bytes do not match"),),
                ))
                continue
            request.staging_path.write_bytes(data)
            results.append(TransferResult(request.key, request.source, TransferStatus.COMPLETE,
                                          len(data), observed))
        return tuple(results)


class MemoryMaterializer:
    def __init__(self, storage):
        self.storage = storage
        self.plan_calls = []
        self.materialize_calls = []

    def plan(self, request, *, policy):
        self.plan_calls.append(request)
        placements = []
        for item in request.inputs.inputs:
            destination = request.target / item.path
            location = self.storage.locations.get(destination)
            if location is not None and item.content is not None and item.content == location.content:
                action, method, size = PlacementAction.KEEP, PlacementMethod.EXISTING, 0
            elif destination.exists() and item.content is not None:
                action, method, size = PlacementAction.CONFLICT, None, None
            else:
                action, method, size = PlacementAction.UNAVAILABLE, request.requested_method, None
            placements.append(Placement(item.id, item.path, action, method, item.content, location, size))
        return MaterializationPlan(request, tuple(placements))

    def materialize(self, plan, *, policy, constraints):
        self.materialize_calls.append((plan, constraints))
        placed = []
        for placement in plan.placements:
            destination = plan.request.target / placement.path
            assert constraints.permits(destination)
            if placement.action in {PlacementAction.INSTALL, PlacementAction.REPAIR}:
                assert placement.location and placement.content
                assert self.storage.verify(placement.location, expected=placement.content).verification is (
                    Verification.VERIFIED
                )
                if destination != placement.location.path:
                    assert not destination.exists()
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(placement.location.path, destination)
                self.storage.locations[destination] = LocatedContent(
                    destination, StorageTier.WORKSPACE, LookupStatus.VERIFIED_RECORD, placement.content,
                )
                data = destination.read_bytes()
                self.storage.evidence[destination] = {
                    name: hashlib.new(name, data).hexdigest() for name in ("sha256", "md5")
                }
                placed.append(replace(placement, action=PlacementAction.KEEP, method=PlacementMethod.EXISTING))
            elif placement.action is PlacementAction.KEEP:
                assert bytes_content(destination.read_bytes()) == placement.content
                placed.append(placement)
            elif placement.action is PlacementAction.SKIP_RELEASED:
                placed.append(placement)
        return MaterializationResult(tuple(placed), len(placed) == len(plan.placements))
