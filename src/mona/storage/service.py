"""Compose the filesystem storage ports and acquire missing Content."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from contextlib import AbstractContextManager, ExitStack
from dataclasses import dataclass, replace
from itertools import groupby
from pathlib import Path

from mona.contracts.common import (
    ExecutionPolicy,
    ProjectFiles,
    WritePurpose,
    WriteScope,
)
from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError
from mona.contracts.sources import DistributionEvidence
from mona.contracts.storage import (
    CacheWriter,
    FileInventory,
    FileVerification,
    InventoryRequest,
    LocatedContent,
    LookupStatus,
    RediscoveryRequest,
    RegistrationRequest,
    SharedPoolSpec,
    StorageTier,
    StoreLookup,
    StoreQuery,
    TransferBudget,
    TransferRequest,
    TransferResult,
    TransferStatus,
)
from mona.core.canonical import ValidationError
from mona.core.file_lock import project_lock
from mona.core.models import Content, LogicalInput
from mona.core.snapshot import Snapshot
from mona.core.state import Availability, FileIdentity, Verification
from mona.storage.cache import PrivateCache, distribution_lock_key, expected_content
from mona.storage.external import ExternalRegistry
from mona.storage.inventory import (
    generate_inventory,
    scoped_identity,
    verify_scoped_file,
)
from mona.storage.journal import (
    PLACEMENT_JOURNAL,
    PROJECT_JOURNAL,
    RELEASE_JOURNAL,
    RESTORE_JOURNAL,
    ProjectJournal,
    _read_journal,
)
from mona.storage.locks import directory_fd
from mona.storage.placement import PlacementEngine, _verify_existing
from mona.storage.pools import StaticSharedPool, StaticSharedPoolAdmin
from mona.storage.transfer import (
    TransferEngine,
    evidence_from_pin,
    verify_staged,
    verify_staged_requests,
)
from mona.storage.workspace import WorkspaceEngine

CACHE_WRITE_PATHS = ("objects", "staging", "index", "locks", "acquisitions", "quarantine")


@dataclass(frozen=True, slots=True)
class AcquiredContent:
    """The per-request transfer outcome and its verified local location, if any."""

    result: TransferResult
    location: LocatedContent | None
    publication_identity: FileIdentity | None = None


@dataclass(frozen=True, slots=True)
class _Acquisition:
    phase: int
    lock_key: str | None
    members: tuple[int, ...]
    query: StoreQuery
    request: TransferRequest
    cacheable: bool


class StorageService:
    """Provide Storage and expose its collaborating ports for scoped operations."""

    def __init__(
        self,
        *,
        cache: PrivateCache | None = None,
        pools: Iterable[SharedPoolSpec] = (),
        registrations: ExternalRegistry | None = None,
        transfer: TransferEngine | None = None,
        workspace_sources: Iterable[tuple[ProjectFiles, Snapshot]] = (),
        publicly_recoverable: Callable[[LogicalInput], bool] | None = None,
    ) -> None:
        self.cache = cache if cache is not None else PrivateCache()
        self.pools = tuple(StaticSharedPool(spec) for spec in pools)
        self.pool_admin = StaticSharedPoolAdmin()
        self.registrations = registrations
        self.transfer = transfer if transfer is not None else TransferEngine()
        self.transaction = ProjectJournal()
        self.workspace = WorkspaceEngine(self, publicly_recoverable=publicly_recoverable)
        self.materializer = PlacementEngine(self, workspace=self.workspace)
        self._publicly_recoverable = publicly_recoverable
        self._workspace_sources = tuple(workspace_sources)
        self._workspace_inputs: tuple[dict[Content, list[str]], ...] = tuple(
            _inputs_by_content(snapshot) for _, snapshot in self._workspace_sources
        )
        self._staged: dict[Content, tuple[LocatedContent, ...]] = {}

    def recover(self, files: ProjectFiles) -> None:
        """Dispatch each durable journal to the service that owns its transition."""
        with project_lock(files.root), directory_fd(files.root) as root:
            recover = {
                PROJECT_JOURNAL: lambda: self.transaction.recover(files),
                RELEASE_JOURNAL: lambda: self.workspace.recover_release(files),
                RESTORE_JOURNAL: lambda: self.workspace.recover_restore(files),
                PLACEMENT_JOURNAL: lambda: self.workspace.recover_placements(files.root),
            }
            try:
                interrupted = tuple(action for name, action in recover.items() if _read_journal(root, name) is not None)
                if len(interrupted) > 1:
                    raise ValidationError("Multiple interrupted workspace mutations conflict")
                if interrupted:
                    interrupted[0]()
            except ValidationError as exc:
                raise OperationError(Diagnostic(
                    ErrorCode.TRANSACTION_CONFLICT, "The local recovery journal is invalid or conflicts with project state.",
                )) from exc

    def materializer_for(self, locations: Iterable[LocatedContent]) -> PlacementEngine:
        """Use the verified operation sources during locked placement."""
        return PlacementEngine(_PlacementSources(locations), workspace=self.workspace)

    def with_staged(self, acquisitions: Iterable[AcquiredContent]) -> StorageService:
        """Expose caller-owned staging files to a new, operation-scoped materializer."""
        staged = defaultdict(list, {content: list(locations) for content, locations in self._staged.items()})
        for acquisition in acquisitions:
            location = acquisition.location
            if (
                location is not None
                and location.tier is StorageTier.STAGING
                and location.content is not None
                and location not in staged[location.content]
            ):
                staged[location.content].append(location)
        scoped = StorageService(
            cache=self.cache,
            pools=(pool.spec for pool in self.pools),
            registrations=self.registrations,
            transfer=self.transfer,
            workspace_sources=self._workspace_sources,
            publicly_recoverable=self._publicly_recoverable,
        )
        scoped._staged = {content: tuple(locations) for content, locations in staged.items()}
        return scoped

    def find(
        self, queries: tuple[StoreQuery, ...], *, policy: ExecutionPolicy
    ) -> tuple[StoreLookup, ...]:
        normalized = tuple(replace(query, content=expected_content(query)) for query in queries)
        return self._find(normalized, policy=policy, local=self._find_local(normalized))

    def find_recovery(
        self, queries: tuple[StoreQuery, ...], *, policy: ExecutionPolicy
    ) -> tuple[StoreLookup, ...]:
        """Look up durable alternate copies without re-entering the Workspace lock."""
        return self._find(queries, policy=policy, local={})

    def hold_recovery(self, contents: tuple[Content, ...]) -> AbstractContextManager[bool]:
        """Keep the cache available as a recovery source throughout a release."""
        return self.cache.protect_recovery()

    def _find(
        self,
        queries: tuple[StoreQuery, ...],
        *,
        policy: ExecutionPolicy,
        local: dict[int, list[LocatedContent]],
    ) -> tuple[StoreLookup, ...]:
        providers = []
        if policy.use_private_cache:
            providers.append(self.cache.find(queries))
        if policy.use_shared_pools:
            providers.extend(pool.find(queries) for pool in self.pools)
        if self.registrations is not None:
            providers.append(self.registrations.find(queries))
        results = []
        for index, query in enumerate(queries):
            locations = list(local.get(index, ()))
            diagnostics = []
            for provider in providers:
                locations.extend(provider[index].locations)
                diagnostics.extend(provider[index].diagnostics)
            results.append(StoreLookup(query.key, tuple(dict.fromkeys(locations)), tuple(diagnostics)))
        return tuple(results)

    def _find_local(self, queries: tuple[StoreQuery, ...]) -> dict[int, list[LocatedContent]]:
        matches: dict[int, list[LocatedContent]] = defaultdict(list)
        contents = {query.content for query in queries if query.content is not None}
        by_content: dict[Content, list[LocatedContent]] = defaultdict(list)
        for (files, snapshot), inputs in zip(self._workspace_sources, self._workspace_inputs, strict=True):
            ids = {input_id: content for content in contents for input_id in inputs.get(content, ())}
            if not ids:
                continue
            try:
                state = self.workspace.inspect(files, snapshot, logical_input_ids=tuple(sorted(ids)))
            except FileNotFoundError:
                continue
            for entry in state.entries:
                if entry.availability is Availability.AVAILABLE and not entry.released:
                    content = ids[entry.input_id]
                    status = (
                        LookupStatus.VERIFIED_RECORD
                        if entry.verification is Verification.VERIFIED else LookupStatus.NEEDS_VERIFICATION
                    )
                    by_content[content].append(LocatedContent(
                        files.root / entry.path, StorageTier.WORKSPACE, status, content
                    ))
        for index, query in enumerate(queries):
            if query.content is not None:
                matches[index].extend(by_content.get(query.content, ()))
                matches[index].extend(
                    location for location in self._staged.get(query.content, ()) if _regular_size(location)
                )
        return matches

    def _pool_matches(
        self, locations: Iterable[LocatedContent],
    ) -> dict[LocatedContent, tuple[StaticSharedPool, LocatedContent]]:
        candidates = tuple(dict.fromkeys(
            location for location in locations if location.tier is StorageTier.SHARED_POOL
        ))
        matches = {}
        for pool in self.pools:
            for location, indexed in pool.match_locations(candidates).items():
                if location not in matches or indexed.trusted_readonly:
                    matches[location] = (pool, indexed)
        return matches

    def revalidate_pool_locations(self, locations: Iterable[LocatedContent]) -> dict[LocatedContent, LocatedContent]:
        return {location: indexed for location, (_, indexed) in self._pool_matches(locations).items()}

    def verifier_for(self, locations: Iterable[LocatedContent]):
        """Use one fresh pool lookup for the batch, then verify selected file bytes."""
        matches = self._pool_matches(locations)

        def verify(location: LocatedContent, *, expected: Content) -> FileVerification:
            if location.tier is not StorageTier.SHARED_POOL:
                return self.verify(location, expected=expected)
            if location.content == expected and (match := matches.get(location)) is not None:
                pool, indexed = match
                return pool._verify_indexed(indexed, expected)
            return FileVerification(expected, Availability.UNKNOWN, Verification.UNKNOWN, diagnostics=(
                Diagnostic(ErrorCode.POOL_UNTRUSTED, "The configured pools cannot verify this location."),
            ))

        return verify

    def verify(self, location: LocatedContent, *, expected: Content) -> FileVerification:
        if location.tier is StorageTier.PRIVATE_CACHE:
            return self.cache.verify_location(location, expected=expected, quarantine=False)
        if location.tier is StorageTier.REGISTERED and location.index_id is not None:
            if self.registrations is not None:
                return self.registrations.verify(location, expected=expected)
            return FileVerification(expected, Availability.UNKNOWN, Verification.UNKNOWN, diagnostics=(
                Diagnostic(ErrorCode.CONTENT_MISSING, "No external registry can verify this location."),
            ))
        if location.tier is StorageTier.SHARED_POOL:
            matched = []
            for pool in self.pools:
                if location.path.is_relative_to(pool.spec.root.absolute()):
                    verification = pool.verify_location(location, expected=expected)
                    if verification.verification is Verification.VERIFIED:
                        return verification
                    matched.append(verification)
            if matched:
                return matched[0]
            return FileVerification(expected, Availability.UNKNOWN, Verification.UNKNOWN, diagnostics=(
                Diagnostic(ErrorCode.POOL_UNTRUSTED, "The configured pools cannot verify this location."),
            ))
        if not location.path.is_absolute() or ".." in location.path.parts:
            return FileVerification(expected, Availability.CONFLICT, Verification.UNKNOWN, diagnostics=(
                Diagnostic(ErrorCode.INVALID_PATH, "The local file path must be absolute and normalized."),
            ))
        root = Path(location.path.anchor)
        return verify_scoped_file(root, location.path.relative_to(root).as_posix(), expected=expected)

    def verify_placement(self, target: Path, item: LogicalInput, *, policy: ExecutionPolicy) -> FileVerification:
        path = target / item.path
        if not path.is_symlink():
            location = LocatedContent(path, StorageTier.WORKSPACE, LookupStatus.NEEDS_VERIFICATION, item.content)
            return self.verify(location, expected=item.content)
        candidates = () if not policy.use_shared_pools else tuple(
            location
            for pool in self.pools
            for lookup in pool.find((StoreQuery(item.id, content=item.content),))
            for location in lookup.locations
        )
        try:
            _verify_existing(target, item, candidates)
        except OperationError as exc:
            return FileVerification(item.content, Availability.CONFLICT, Verification.MISMATCH,
                                    diagnostics=(exc.diagnostic,))
        except OSError:
            return FileVerification(item.content, Availability.UNKNOWN, Verification.UNKNOWN, diagnostics=(
                Diagnostic(ErrorCode.IO_ERROR, "The placement could not be read."),
            ))
        return FileVerification(item.content, Availability.AVAILABLE, Verification.VERIFIED, item.content)

    @staticmethod
    def evidence_from_pin(request: TransferRequest, *, content: Content) -> bool | None:
        return evidence_from_pin(request, content=content)

    @staticmethod
    def verify_evidence(
        path: Path, requests: tuple[TransferRequest, ...], *, expected: Content,
    ) -> tuple[bool, ...]:
        return verify_staged_requests(path, requests, expected=expected)

    def inventory(self, request: InventoryRequest) -> FileInventory:
        return generate_inventory(request)

    def register(self, request: RegistrationRequest) -> tuple[LocatedContent, ...]:
        if self.registrations is None:
            raise OperationError(Diagnostic(
                ErrorCode.INVALID_ARGUMENT, "Configure a private registry before registering external files."
            ))
        return self.registrations.register(request)

    def rediscover(
        self, request: RediscoveryRequest, *, policy: ExecutionPolicy
    ) -> tuple[LocatedContent, ...]:
        return self.workspace.rediscover(request, policy=policy)

    def acquire_into_store(
        self,
        requests: Iterable[TransferRequest],
        *,
        policy: ExecutionPolicy,
        budget: TransferBudget,
        staging_scope: WriteScope | None = None,
        cache_scope: WriteScope | None = None,
    ) -> tuple[AcquiredContent, ...]:
        """Reuse verified files and transfer a deduplicated batch under one budget.

        Cache writes use cache-owned staging. New private files with no writable
        cache, and public-only transfers, require an explicit staging scope.
        Identical requests may share the returned location. Each result reports
        the body bytes spent by its representative request, or zero for reuse.
        """
        if cache_scope is not None and (
            cache_scope.purpose is not WritePurpose.CONTENT_STORE or not cache_scope.recursive
            or any(not cache_scope.permits(self.cache.root / name) for name in CACHE_WRITE_PATHS)
        ):
            raise OperationError(Diagnostic(
                ErrorCode.APPROVAL_MISMATCH, "The private cache is outside the authorized write scope.",
            ))
        batch = tuple(requests)
        queries = tuple(_query(request) for request in batch)
        ready = self._reuse(batch, queries, policy)
        groups = self._groups(batch, queries, ready, policy)
        rejected = self.transfer.preflight(
            (group.request for group in groups), policy=policy, budget=budget
        ) if groups else None
        if rejected is not None:
            for group, result in zip(groups, rejected, strict=True):
                _record_group(ready, batch, group, AcquiredContent(result, None))
        else:
            self._check_staging(groups, staging_scope)
            # Distribution writers may take a Content lock while committing.
            # Keep their windows separate from windows holding Content locks.
            for window in _lock_windows(groups, policy.concurrency):
                self._acquire_window(window, batch, ready, policy=policy, budget=budget)
        return tuple(ready[index] for index in range(len(batch)))

    def _reuse(
        self, batch: tuple[TransferRequest, ...], queries: tuple[StoreQuery, ...], policy: ExecutionPolicy
    ) -> dict[int, AcquiredContent]:
        eligible = tuple(
            index for index, request in enumerate(batch)
            if not request.public_only and (
                expected_content(queries[index]) is not None
                or distribution_lock_key(queries[index]) is not None
            )
        )
        verdicts: dict[tuple[LocatedContent, Content], bool] = {}
        ready: dict[int, AcquiredContent] = {}
        lookups = self.find(tuple(queries[index] for index in eligible), policy=policy)
        verify = self.verifier_for(location for lookup in lookups for location in lookup.locations)
        for index, lookup in zip(eligible, lookups, strict=True):
            request = batch[index]
            for location in lookup.locations:
                content = location.content
                if content is None or location.status in {LookupStatus.MISSING, LookupStatus.UNAVAILABLE}:
                    continue
                key = (location, content)
                if key not in verdicts:
                    verification = (
                        self.cache.verify_location(location, expected=content)
                        if location.tier is StorageTier.PRIVATE_CACHE and policy.cache_write_allowed
                        else verify(location, expected=content)
                    )
                    verdicts[key] = verification.verification is Verification.VERIFIED
                if verdicts[key] and _matches_request(location, request):
                    ready[index] = _reuse_result(location, request)
                    break
        return ready

    def _groups(
        self,
        batch: tuple[TransferRequest, ...],
        queries: tuple[StoreQuery, ...],
        ready: dict[int, AcquiredContent],
        policy: ExecutionPolicy,
    ) -> tuple[_Acquisition, ...]:
        groups: dict[object, list[int]] = defaultdict(list)
        for index, (request, query) in enumerate(zip(batch, queries, strict=True)):
            if index in ready:
                continue
            content = expected_content(query)
            distribution = distribution_lock_key(query)
            if request.public_only:
                identity: object = index
            elif content is not None:
                identity = content
            elif distribution is not None:
                identity = (
                    distribution, tuple(sorted(request.source.checksums.items())), tuple(request.evidence.checksums),
                    request.evidence.immutable_version, request.evidence.current_version_confirmed,
                    request.source.bsd_checksum, request.evidence.bsd_checksum,
                )
            else:
                identity = index
            groups[identity].append(index)

        result = []
        for members in groups.values():
            index = next((index for index in members if batch[index].locations), members[0])
            request, query = batch[index], queries[index]
            content = expected_content(query)
            locations = tuple(dict.fromkeys(locator for member in members for locator in batch[member].locations))
            request = replace(request, locations=locations)
            if content is not None and len(members) > 1:
                # A fixed pin establishes the shared byte identity. Check each
                # member's distribution constraints before publishing that pin.
                request = replace(
                    request, source=replace(request.source, checksums={}, bsd_checksum=None), expected=content,
                    evidence=DistributionEvidence(),
                )
                query = replace(query, content=content, source=None, evidence=None)
            cacheable = not request.public_only and policy.cache_write_allowed and self.cache.writable
            phase, lock_key = 2, None
            if cacheable:
                if content is None:
                    phase, lock_key = 0, distribution_lock_key(query)
                else:
                    phase, lock_key = 1, content.sha256
            ordered = (index, *(member for member in members if member != index))
            result.append(_Acquisition(phase, lock_key, ordered, query, request, cacheable))
        return tuple(sorted(result, key=lambda group: (group.phase, group.lock_key or "", group.members[0])))

    @staticmethod
    def _check_staging(groups: tuple[_Acquisition, ...], scope: WriteScope | None) -> None:
        paths = set()
        for group in groups:
            if group.cacheable:
                continue
            path = group.request.staging_path
            if (
                scope is None or scope.purpose is not WritePurpose.STAGING
                or not path.is_absolute() or ".." in path.parts or not scope.permits(path)
            ):
                raise OperationError(Diagnostic(
                    ErrorCode.APPROVAL_MISMATCH, "Transfer staging is outside the authorized write scope."
                ))
            if path in paths:
                raise OperationError(Diagnostic(
                    ErrorCode.PATH_CONFLICT, "Distinct acquisitions cannot share a staging destination."
                ))
            paths.add(path)

    def _acquire_window(
        self,
        groups: Sequence[_Acquisition],
        batch: tuple[TransferRequest, ...],
        ready: dict[int, AcquiredContent],
        *,
        policy: ExecutionPolicy,
        budget: TransferBudget,
    ) -> None:
        with ExitStack() as locks:
            pending: list[tuple[_Acquisition, TransferRequest, CacheWriter | None]] = []
            for group in groups:
                try:
                    writer = locks.enter_context(self.cache.writer(group.query)) if group.cacheable else None
                    existing = writer.existing if writer is not None else None
                    if existing is not None:
                        _record_group(ready, batch, group, _reuse_result(existing, group.request))
                        continue
                    request = group.request if writer is None else replace(
                        group.request, staging_path=writer.staging_path
                    )
                    pending.append((group, request, writer))
                except OperationError as exc:
                    outcome = _failure(group.request, exc.diagnostic)
                    _record_group(ready, batch, group, outcome)
                except OSError as exc:
                    _record_group(ready, batch, group, _failure(group.request, _cache_io_diagnostic(exc)))
            if not pending:
                return
            outcomes = self.transfer.acquire(
                (request for _, request, _ in pending), policy=policy, budget=budget
            )
            for (group, request, writer), result in zip(pending, outcomes, strict=True):
                accepted = _transferred_members(batch, group, request, result)
                outcome = (
                    self._publish(request, result, writer)
                    if result.content is None or accepted else _content_mismatch(request, result.received_bytes)
                )
                _record_group(ready, batch, group, outcome, accepted=accepted)

    @staticmethod
    def _publish(
        request: TransferRequest, result: TransferResult, writer: CacheWriter | None
    ) -> AcquiredContent:
        if result.content is None:
            return AcquiredContent(result, None)
        try:
            location = writer.commit(result.content) if writer is not None else LocatedContent(
                request.staging_path, StorageTier.STAGING, LookupStatus.VERIFIED_RECORD, result.content
            )
        except OperationError as exc:
            return _failure(request, exc.diagnostic, received_bytes=result.received_bytes)
        except OSError as exc:
            return _failure(request, _cache_io_diagnostic(exc), received_bytes=result.received_bytes)
        return AcquiredContent(result, location, getattr(writer, "publication_identity", None))


class _PlacementSources:
    def __init__(self, locations: Iterable[LocatedContent]) -> None:
        self._by_content = defaultdict(list)
        for location in dict.fromkeys(locations):
            self._by_content[location.content].append(location)

    def find(self, queries: tuple[StoreQuery, ...], *, policy: ExecutionPolicy) -> tuple[StoreLookup, ...]:
        return tuple(StoreLookup(query.key, tuple(self._by_content.get(query.content, ()))) for query in queries)


def _inputs_by_content(snapshot: Snapshot) -> dict[Content, list[str]]:
    index: dict[Content, list[str]] = defaultdict(list)
    for item in snapshot.inputs:
        if item.content is not None:
            index[item.content].append(item.id)
    return index


def _regular_size(location: LocatedContent) -> bool:
    try:
        root = Path(location.path.anchor)
        identity = scoped_identity(root, location.path.relative_to(root).as_posix())
    except (OSError, ValidationError):
        return False
    return location.content is not None and int(identity.size) == location.content.size


def _query(request: TransferRequest) -> StoreQuery:
    return StoreQuery(request.key, request.expected, request.source, request.evidence)


def _matches_request(location: LocatedContent, request: TransferRequest) -> bool:
    content = location.content
    if content is None:
        return False
    if request.expected not in {None, content} or request.evidence.size not in {None, content.size}:
        return False
    if not _has_source_checks(request):
        return True
    try:
        return verify_staged(location.path, request) == content
    except OperationError:
        return False


def _has_source_checks(request: TransferRequest) -> bool:
    return bool(
        request.source.checksums or request.evidence.checksums
        or request.source.bsd_checksum is not None or request.evidence.bsd_checksum is not None
    )


def _reuse_result(location: LocatedContent, request: TransferRequest) -> AcquiredContent:
    return AcquiredContent(
        TransferResult(request.key, request.source, TransferStatus.COMPLETE, 0, location.content),
        location,
    )


def _failure(
    request: TransferRequest, diagnostic: Diagnostic, *, received_bytes: int = 0
) -> AcquiredContent:
    return AcquiredContent(
        TransferResult(request.key, request.source, TransferStatus.FAILED, received_bytes, diagnostics=(diagnostic,)),
        None,
    )


def _cache_io_diagnostic(error: OSError) -> Diagnostic:
    code = ErrorCode.PERMISSION_DENIED if isinstance(error, PermissionError) else ErrorCode.IO_ERROR
    return Diagnostic(code, "The private cache object could not be staged or published.")


def _content_mismatch(request: TransferRequest, received_bytes: int = 0) -> AcquiredContent:
    return _failure(request, Diagnostic(
        ErrorCode.CONTENT_MISMATCH, "The acquired Content does not match this request."
    ), received_bytes=received_bytes)


def _lock_windows(
    groups: tuple[_Acquisition, ...], capacity: int
) -> Iterable[tuple[_Acquisition, ...]]:
    for _, phase in groupby(groups, key=lambda group: group.phase):
        window = []
        held = set()
        for group in phase:
            if len(window) == capacity or group.lock_key in held:
                yield tuple(window)
                window.clear()
                held.clear()
            window.append(group)
            if group.lock_key is not None:
                held.add(group.lock_key)
        if window:
            yield tuple(window)


def _transferred_members(
    batch: tuple[TransferRequest, ...],
    group: _Acquisition,
    request: TransferRequest,
    result: TransferResult,
) -> set[int]:
    if result.content is None:
        return set()
    if len(group.members) == 1 or group.query.source is not None:
        return set(group.members)
    return _matching_members(request.staging_path, result.content, batch, group.members)


def _matching_members(
    path: Path, content: Content, batch: tuple[TransferRequest, ...], indices: tuple[int, ...],
) -> set[int]:
    eligible = tuple(
        index for index in indices
        if batch[index].expected in {None, content} and batch[index].evidence.size in {None, content.size}
    )
    checks = tuple(index for index in eligible if _has_source_checks(batch[index]))
    if not checks:
        return set(eligible)
    try:
        matched = verify_staged_requests(path, tuple(batch[index] for index in checks), expected=content)
    except OperationError:
        return set()
    return (set(eligible) - set(checks)) | {index for index, match in zip(checks, matched, strict=True) if match}


def _record_group(
    ready: dict[int, AcquiredContent],
    batch: tuple[TransferRequest, ...],
    group: _Acquisition,
    outcome: AcquiredContent,
    *,
    accepted: set[int] | None = None,
) -> None:
    location = outcome.location
    if location is not None and accepted is None:
        accepted = _matching_members(location.path, outcome.result.content, batch, group.members)
    for index in group.members:
        request = batch[index]
        received = outcome.result.received_bytes if index == group.members[0] else 0
        if location is not None:
            matches = index in accepted
            ready[index] = (
                replace(outcome, result=replace(
                    outcome.result, key=request.key, source=request.source, received_bytes=received,
                ))
                if matches else _content_mismatch(request, received)
            )
        else:
            ready[index] = AcquiredContent(
                replace(
                    outcome.result, key=request.key, source=request.source, received_bytes=received,
                    diagnostics=tuple(
                        replace(diagnostic, request_key=request.key) if diagnostic.request_key is not None else diagnostic
                        for diagnostic in outcome.result.diagnostics
                    ),
                ), None
            )
