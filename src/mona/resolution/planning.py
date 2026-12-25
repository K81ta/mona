"""Read-only resolution, resource estimates, and strict plan approval."""

from __future__ import annotations

from collections import defaultdict
from contextlib import nullcontext
from dataclasses import asdict, dataclass, field, replace
from enum import StrEnum
from pathlib import Path, PurePosixPath
from tempfile import gettempdir

from mona.contracts.common import (
    Completeness,
    CompletenessStatus,
    ExecutionPolicy,
    InputScope,
    InputSet,
    Selector,
    SelectorKind,
    WritePurpose,
    WriteScope,
)
from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError, Severity
from mona.contracts.resolution import (
    ApprovalLimits,
    ApprovalResult,
    ApprovedPlan,
    ChangeKind,
    ChangeSet,
    Comparison,
    ContentTransition,
    DiffEngine,
    DiffRequest,
    Plan,
    PlannedInput,
    PlanOperation,
    PlanRequest,
    PlanSemantics,
    PlanTotals,
    ProjectView,
    ResolvedInputs,
)
from mona.contracts.sources import (
    ChecksumEvidence,
    Distribution,
    DistributionEvidence,
    DistributionSet,
    EvidenceBasis,
    ProviderRegistry,
    ResolutionStatus,
    UpstreamStatus,
)
from mona.contracts.storage import (
    LocatedContent,
    LookupStatus,
    MaterializationRequest,
    Materializer,
    PlacementAction,
    PlacementMode,
    Storage,
    StorageTier,
    StoreLookup,
    StoreQuery,
    Workspace,
)
from mona.core.canonical import ValidationError, canonicalize, digest
from mona.core.intent import Request
from mona.core.models import (
    Content,
    LogicalInput,
    LogicalInputOrigin,
    Source,
    initial_logical_input_id,
)
from mona.core.pending import PendingResolution, validate_pending_context
from mona.core.snapshot import (
    RequestLayout,
    RequestResolution,
    Snapshot,
    SnapshotMetadata,
)
from mona.core.state import Availability, PlacementMethod, Verification

from .diff import source_coordinates as _coordinates
from .pending import validate_pending
from .scope import project_input_set, project_requests, select_input_ids


class Acquisition(StrEnum):
    PLACED = "placed"
    REUSE = "reuse"
    CONDITIONAL_REUSE = "conditional_reuse"
    DOWNLOAD = "download"
    LOCAL = "local"
    RELEASED = "released"
    VERIFY = "verify"
    BLOCKED = "blocked"


@dataclass(frozen=True, slots=True)
class InputAssessment:
    logical_input_id: str
    content_key: str
    size: int | None
    action: Acquisition
    locations: tuple[LocatedContent, ...] = ()
    evidence: tuple[tuple[Source, DistributionEvidence], ...] = ()
    local_path: str | None = None
    diagnostics: tuple[Diagnostic, ...] = ()
    required_source_check: bool = False
    independently_expected: Content | None = None


@dataclass(frozen=True, slots=True)
class PlanAssessment:
    inputs: tuple[InputAssessment, ...] = ()
    materialized_contents: int = 0
    reusable_contents: int = 0
    conditional_reuse_contents: int = 0
    conflicts: int = 0
    adopted: PendingResolution | None = None


@dataclass(frozen=True, slots=True)
class ResolutionPlan(Plan):
    assessment: PlanAssessment = field(default_factory=PlanAssessment)


@dataclass(frozen=True, slots=True)
class ResolutionPlanRequest(PlanRequest):
    placement_mode: PlacementMode = PlacementMode.NORMAL
    requested_method: PlacementMethod | None = None
    rebind_ids: tuple[str, ...] = ()
    rebind_members: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class ApprovedResolutionPlan(ApprovedPlan):
    placement_mode: PlacementMode
    requested_method: PlacementMethod | None
    rebind_ids: tuple[str, ...]
    resolution_evidence_id: str | None
    rebind_members: tuple[tuple[str, str], ...] = ()

    def to_dict(self) -> dict:
        return {
            "semantics_id": self.semantics_id,
            "limits": asdict(self.limits),
            "placement_mode": self.placement_mode.value,
            "requested_method": self.requested_method.value if self.requested_method is not None else None,
            "rebind_ids": list(self.rebind_ids),
            "resolution_evidence_id": self.resolution_evidence_id,
            **({"rebind_members": [list(pair) for pair in self.rebind_members]} if self.rebind_members else {}),
        }

    @property
    def id(self) -> str:
        return digest("approval", self.to_dict())


@dataclass(slots=True)
class _Definition:
    definition: PendingResolution | Snapshot | None = None
    adopt: bool = False
    distributions: dict[str, Distribution] = field(default_factory=dict)
    transitions: dict[str, ContentTransition] = field(default_factory=dict)
    local_paths: dict[str, str] = field(default_factory=dict)
    resolutions: list[DistributionSet] = field(default_factory=list)
    diagnostics: list[Diagnostic] = field(default_factory=list)


_METADATA_OPERATIONS = {PlanOperation.SYNC, PlanOperation.UPDATE, PlanOperation.RESOLVE}
_TRANSFER_OPERATIONS = {PlanOperation.SYNC, PlanOperation.UPDATE, PlanOperation.RESTORE, PlanOperation.MATERIALIZE,
                        PlanOperation.PUBLIC_VERIFY}
_REUSABLE = {LookupStatus.VERIFIED_RECORD, LookupStatus.NEEDS_VERIFICATION}
_FRESH_CHECKSUM = {EvidenceBasis.CURRENT_UPSTREAM, EvidenceBasis.USER_EXPECTATION,
                   EvidenceBasis.MEASURED_BYTES}


def _diagnostic(code, message, item=None, *, request_key=None, severity=Severity.ERROR):
    return Diagnostic(code, message, severity, logical_input_id=item.id if item else None,
                      request_key=request_key)


def _public_evidence(
    request: Request, distribution: Distribution,
) -> tuple[Source, DistributionEvidence]:
    source = distribution.source
    evidence = distribution.evidence
    checksums = list(evidence.checksums)
    known = dict(source.checksums)
    if not (evidence.immutable_version and evidence.current_version_confirmed):
        for datum in checksums:
            if datum.basis is EvidenceBasis.HISTORICAL_RECORD and known.get(datum.algorithm) == datum.checksum:
                known.pop(datum.algorithm)
    for datum in (*checksums, *(ChecksumEvidence(k, v, EvidenceBasis.USER_EXPECTATION)
                                for k, v in request.expected_checksums.items())):
        if datum.basis in _FRESH_CHECKSUM:
            previous = known.setdefault(datum.algorithm, datum.checksum)
            if previous != datum.checksum:
                raise OperationError(_diagnostic(
                    ErrorCode.CONTENT_MISMATCH, "The declared checksum conflicts with Source evidence",
                    request_key=request.key,
                ))
        if datum not in checksums:
            checksums.append(datum)
    bsd = source.bsd_checksum or evidence.bsd_checksum
    if source.bsd_checksum not in {None, bsd} or evidence.bsd_checksum not in {None, bsd}:
        raise ValidationError("Inconsistent BSD checksum evidence")
    if source.provider != "local":
        source = replace(source, checksums=known, bsd_checksum=bsd)
    return source, replace(evidence, checksums=tuple(sorted(
        checksums, key=lambda datum: (datum.algorithm, datum.checksum, datum.basis.value),
    )))


def _suggested_path(request: Request, distribution: Distribution) -> str | None:
    suggestion = distribution.suggested_path or distribution.source.member or request.path
    if suggestion is None and request.url is not None:
        from urllib.parse import urlsplit

        suggestion = PurePosixPath(urlsplit(request.url).path).name or "download"
    return suggestion


def _path(request: Request, suggestion: str | None) -> str:
    if request.output is not None:
        return request.output
    if suggestion is None:
        raise ValidationError("Source resolution did not supply a placement path")
    return f"{request.placement}/{suggestion}" if request.placement is not None else suggestion


def _stored_layout(request: Request, paths: dict[str, str]) -> RequestLayout:
    return RequestLayout(paths, request.placement, request.output)


def _same_layout(request: Request, prior: RequestResolution) -> bool:
    return prior.fingerprint == request.fingerprint or (
        prior.layout is not None and
        (request.placement, request.output) == (prior.layout.placement, prior.layout.output)
    )


def _evidence_query(evidence: DistributionEvidence) -> bool:
    if any(checksum.basis in _FRESH_CHECKSUM for checksum in evidence.checksums):
        return True
    return (
        evidence.immutable_version and evidence.current_version_confirmed
        and any(checksum.basis is EvidenceBasis.HISTORICAL_RECORD
                for checksum in evidence.checksums)
    )


def _applicable_evidence(evidence: DistributionEvidence) -> DistributionEvidence:
    if evidence.immutable_version and evidence.current_version_confirmed:
        fresh = {checksum.algorithm for checksum in evidence.checksums if checksum.basis in _FRESH_CHECKSUM}
        return replace(evidence, checksums=tuple(
            checksum for checksum in evidence.checksums
            if checksum.basis in _FRESH_CHECKSUM or checksum.algorithm not in fresh
        ))
    return replace(evidence, checksums=tuple(
        checksum for checksum in evidence.checksums if checksum.basis in _FRESH_CHECKSUM
    ))


def _verified_identity(evidence: DistributionEvidence) -> Content | None:
    if evidence.size is None:
        return None
    for checksum in evidence.checksums:
        if checksum.algorithm == "sha256" and checksum.basis in _FRESH_CHECKSUM:
            return Content(checksum.checksum, evidence.size)
    return None


def _combine_size(values) -> int | None:
    quantities = tuple(values)
    return None if None in quantities else sum(quantities)


def _tier_allowed(tier: StorageTier, policy: ExecutionPolicy) -> bool:
    if tier is StorageTier.PRIVATE_CACHE:
        return policy.use_private_cache
    if tier is StorageTier.SHARED_POOL:
        return policy.use_shared_pools
    return tier is not StorageTier.STAGING


def _local_members(records, paths):
    return {member: paths[record.key] for record in records if record.key in paths for member in record.members}


class ResolutionPlanner:
    def __init__(
        self,
        providers: ProviderRegistry,
        storage: Storage,
        *,
        materializer: Materializer | None = None,
        workspace: Workspace | None = None,
        diff: DiffEngine | None = None,
        staging_root: Path | None = None,
        cache_root: Path | None = None,
        cache_write_paths: tuple[str, ...] = ("objects", "staging", "index", "locks"),
    ) -> None:
        if diff is None:
            from .diff import UnifiedDiffEngine

            diff = UnifiedDiffEngine()
        self.providers = providers
        self.storage = storage
        self.materializer = materializer
        self.workspace = workspace
        self.diff = diff
        self.staging_root = (staging_root or Path(gettempdir())).resolve()
        self.cache_root = cache_root
        self.cache_write_paths = cache_write_paths

    @staticmethod
    def target(request: PlanRequest) -> Path | None:
        return request.target if request.target is not None else (
            request.project.files.root if request.project is not None else None
        )

    def _resolve(self, request: Request, policy: ExecutionPolicy) -> DistributionSet:
        if request.provider == "local":
            return DistributionSet(
                request.key, ResolutionStatus.COMPLETE,
                (Distribution(Source("local"), suggested_path=request.path),),
            )
        if policy.offline:
            if request.provider == "url":
                return DistributionSet(
                    request.key, ResolutionStatus.COMPLETE, (Distribution(Source("url", url=request.url)),),
                )
            return DistributionSet(
                request.key, ResolutionStatus.UNKNOWN, (),
                (_diagnostic(ErrorCode.OFFLINE, "Archive membership requires online metadata",
                             request_key=request.key),),
            )
        try:
            # The planner applies the portable layout rule to the provider's member path.
            result = self.providers.get(request.provider).resolve(replace(request, placement=None), policy=policy)
        except OperationError as exc:
            return DistributionSet(request.key, ResolutionStatus.UNKNOWN, (), (exc.diagnostic,))
        if result.request_key != request.key:
            return DistributionSet(
                request.key, ResolutionStatus.UNKNOWN, (),
                (_diagnostic(ErrorCode.RESOLUTION_INCOMPLETE, "Provider returned a different request",
                             request_key=request.key),),
            )
        return result

    def _resolve_intent(self, request: PlanRequest, project: ProjectView) -> _Definition:
        intent, snapshot = project.intent, project.snapshot
        if intent is None:
            return _Definition(diagnostics=[
                _diagnostic(ErrorCode.INVALID_INTENT, "Synchronization requires an Intent")
            ])
        try:
            validate_pending(project)
        except OperationError as exc:
            return _Definition(diagnostics=[exc.diagnostic])

        local_paths = {item.key: item.path for item in intent.requests if item.provider == "local"}
        if project.pending is not None:
            if getattr(request, "rebind_members", ()):
                return _Definition(diagnostics=[
                    _diagnostic(ErrorCode.PENDING_CONFLICT, "Finish or discard the adopted resolution before rebinding")
                ])
            return _Definition(
                project.pending, local_paths=_local_members(project.pending.requests, local_paths),
            )
        records = {record.key: record for record in snapshot.requests} if snapshot else {}
        pinned = {item.id: item for item in snapshot.inputs} if snapshot else {}
        refresh = request.operation is PlanOperation.UPDATE and request.policy.allow_content_change
        scoped_refresh = refresh and snapshot is not None and (
            not request.scope.all_inputs or bool(request.scope.exclude)
        )
        declared_ids = None
        if scoped_refresh and not request.scope.all_inputs and all(
            selector.kind is SelectorKind.LOGICAL_INPUT and selector.value in pinned
            for selector in (*request.scope.include, *request.scope.exclude)
        ):
            declared_ids = select_input_ids(request.scope, snapshot)
        rebind_pairs = getattr(request, "rebind_members", ())
        assignments = dict(rebind_pairs)
        rebind_ids = set(getattr(request, "rebind_ids", ())) | assignments.keys()
        if len(assignments) != len(rebind_pairs):
            return _Definition(diagnostics=[
                _diagnostic(ErrorCode.INVALID_ARGUMENT, "A logical input has more than one explicit Source mapping")
            ])
        if (
            snapshot is not None and snapshot.intent_fingerprint == intent.fingerprint
            and not refresh and not assignments
        ):
            return _Definition(snapshot, local_paths=_local_members(snapshot.requests, local_paths))

        result = _Definition()
        members = {}
        new_records = []
        url_resolutions = {}
        unused_assignments = set(assignments)
        for declared in sorted(intent.requests, key=lambda value: value.key):
            prior = records.get(declared.key)
            old = tuple(pinned[member] for member in prior.members) if prior else ()
            request_refresh = refresh and declared.provider != "snapshot" and (
                declared_ids is None or prior is None or prior.fingerprint != declared.fingerprint
                or bool(set(prior.members) & declared_ids)
            )
            if prior and prior.fingerprint == declared.fingerprint and (
                not request_refresh or declared.provider == "snapshot"
            ):
                members[declared.key] = old
                new_records.append(prior)
                if old and declared.provider == "local":
                    result.local_paths.update({item.id: declared.path for item in old})
                continue
            if prior is not None and prior.layout is not None and not request_refresh and (
                prior.fingerprint == replace(
                    declared, placement=prior.layout.placement, output=prior.layout.output,
                ).fingerprint
            ):
                try:
                    members[declared.key] = tuple(
                        replace(item, path=_path(declared, declared.path if declared.provider == "local"
                                                 else prior.layout.paths.get(item.id))) for item in old
                    )
                    new_records.append(replace(prior, fingerprint=declared.fingerprint,
                                               layout=_stored_layout(declared, dict(prior.layout.paths))))
                    if declared.provider == "local":
                        result.local_paths.update({item.id: declared.path for item in old})
                except ValidationError:
                    result.diagnostics.append(_diagnostic(
                        ErrorCode.RESOLUTION_INCOMPLETE, "A concrete member has no adopted default placement",
                        request_key=declared.key,
                    ))
                continue
            if declared.provider == "url":
                resolution = url_resolutions.get(declared.url)
                if resolution is None:
                    query = replace(declared, placement=None, output=None, expected_checksums={})
                    resolution = self._resolve(query, request.policy)
                    url_resolutions[declared.url] = resolution
                if resolution.request_key != declared.key:
                    resolution = replace(
                        resolution, request_key=declared.key,
                        diagnostics=tuple(replace(row, request_key=declared.key) for row in resolution.diagnostics),
                    )
            else:
                resolution = self._resolve(declared, request.policy)
            result.resolutions.append(resolution)
            result.diagnostics.extend(resolution.diagnostics)
            if resolution.status is not ResolutionStatus.COMPLETE or not resolution.distributions:
                result.diagnostics.append(_diagnostic(
                    ErrorCode.RESOLUTION_INCOMPLETE, "A request did not resolve to complete concrete membership",
                    request_key=declared.key,
                ))
                continue
            rows = []
            paths = {}
            prior_inputs = {item.id: item for item in old}
            try:
                distributions = {}
                for distribution in sorted(resolution.distributions, key=lambda value: (
                    canonicalize(value.source.to_dict()), value.occurrence_key or "", value.suggested_path or "",
                )):
                    suggested_path = _suggested_path(declared, distribution)
                    path = _path(declared, suggested_path)
                    generated = initial_logical_input_id(LogicalInputOrigin(
                        declared.key, distribution.source, path, distribution.occurrence_key,
                    ))
                    if generated in distributions:
                        raise ValidationError("Duplicate resolved logical occurrence")
                    distributions[generated] = (distribution, path, suggested_path)
                explicit = {item_id: assignments[item_id] for item_id in prior_inputs.keys() & assignments.keys()}
                matches = self._match_members(declared, prior_inputs, distributions, rebind_ids, explicit)
                unused_assignments.difference_update(explicit)
                for generated, (distribution, path, suggested_path) in distributions.items():
                    matched = prior_inputs.get(matches.get(generated))
                    item = self._make_member(
                        declared, distribution, generated, path, matched, request_refresh, result,
                        rebind_ids=rebind_ids, prior=prior,
                    )
                    rows.append(item)
                    if suggested_path is not None and declared.provider != "local":
                        paths[item.id] = suggested_path
                matched_ids = {item.id for item in rows}
                old_ids = prior_inputs.keys()
                if not request_refresh and old_ids - matched_ids and matched_ids - old_ids:
                    raise OperationError(_diagnostic(
                        ErrorCode.SOURCE_AMBIGUOUS, "A request would replace existing logical occurrences",
                        request_key=declared.key,
                    ))
                members[declared.key] = tuple(rows)
                new_records.append(RequestResolution(
                    declared.key, declared.fingerprint, tuple(item.id for item in rows), _stored_layout(declared, paths),
                ))
            except (OperationError, ValidationError) as exc:
                result.diagnostics.append(
                    exc.diagnostic if isinstance(exc, OperationError) else _diagnostic(
                        ErrorCode.SOURCE_AMBIGUOUS, "A concrete distribution or lineage is ambiguous",
                        request_key=declared.key,
                    )
                )
        if any(entry.severity is Severity.ERROR for entry in result.diagnostics):
            return result
        if unused_assignments:
            result.diagnostics.append(_diagnostic(
                ErrorCode.SOURCE_AMBIGUOUS, "An explicit Source mapping requires a resolved edit to its prior request",
            ))
            return result
        if scoped_refresh:
            try:
                members, new_records = self._scope_update(
                    request, snapshot, members, records, new_records, pinned, result,
                )
            except (OperationError, ValidationError) as exc:
                result.diagnostics.append(exc.diagnostic if isinstance(exc, OperationError) else _diagnostic(
                    ErrorCode.RESOLUTION_INCOMPLETE, "The scoped update cannot preserve the unselected definition",
                ))
                return result
        by_id = {item.id: item for group in members.values() for item in group}
        inputs = tuple(by_id.values())
        try:
            selections, bindings = intent.resolve_relationships(members)
            imports = tuple(
                replace(record, members=kept)
                for record in (snapshot.imports if snapshot else ())
                if (kept := tuple(member for member in record.members
                                  if member.target_input_id in by_id))
            )
            result.definition = PendingResolution(
                inputs, tuple(new_records), intent.fingerprint,
                base_snapshot_id=snapshot.snapshot_id if snapshot else None,
                selections=selections,
                bindings=bindings,
                metadata=snapshot.metadata if snapshot else SnapshotMetadata(),
                imports=imports,
                adopted_sizes={
                    item.id: result.distributions[item.id].evidence.size
                    for item in inputs if item.content is None and item.id in result.distributions
                    and result.distributions[item.id].evidence.size is not None
                },
            )
            adopted_intent = intent.with_pending(result.definition.pending_id, result.definition.record_id)
            validate_pending_context(result.definition, adopted_intent, snapshot)
            if (
                snapshot is not None and not result.definition.unpinned
                and not any(action is ContentTransition.REBIND for action in result.transitions.values())
                and snapshot.snapshot_id == result.definition.promote().snapshot_id
            ):
                result.definition = snapshot
                return result
        except ValidationError:
            result.definition = None
            result.diagnostics.append(_diagnostic(
                ErrorCode.RESOLUTION_INCOMPLETE, "Resolved inputs could not form a consistent adopted definition",
            ))
            return result
        result.adopt = True
        return result

    @staticmethod
    def _scope_update(request, snapshot, members, old_records, new_records, pinned, result):
        old_members = {
            key: tuple(pinned[item_id] for item_id in record.members)
            for key, record in old_records.items()
        }
        combined = {**pinned, **{item.id: item for group in members.values() for item in group}}
        choices = {
            key: tuple(combined[item_id] for item_id in sorted({
                row.id for row in (*old_members.get(key, ()), *group)
            })) for key, group in members.items()
        }
        selections, bindings = request.project.intent.resolve_relationships(choices)
        scope_inputs = {item.id: item for group in choices.values() for item in group}
        effective = InputSet(tuple(scope_inputs.values()), selections, bindings)
        selected = select_input_ids(request.scope, effective, snapshot)
        if any(item.id not in selected for key in old_members.keys() - members.keys()
               for item in old_members[key]):
            raise ValidationError("An edited request removes unselected members")
        projected = {}
        retained_new = set()
        for key, group in members.items():
            if key not in old_members:
                projected[key] = group
                retained_new.update(item.id for item in group)
                continue
            projected[key] = (
                tuple(item for item in old_members.get(key, ()) if item.id not in selected)
                + tuple(item for item in group if item.id in selected)
            )
        for item_id in result.transitions.keys() - selected - retained_new:
            result.transitions.pop(item_id, None)
            result.distributions.pop(item_id, None)
        records = []
        for record in new_records:
            members = tuple(item.id for item in projected[record.key])
            updated = record.with_members(members)
            prior = old_records.get(record.key)
            if updated.layout is not None and prior is not None and prior.layout is not None:
                retained = prior.with_members(tuple(item_id for item_id in members if item_id not in selected))
                layout = replace(updated.layout, paths={**updated.layout.paths, **retained.layout.paths})
                updated = replace(updated, layout=layout)
            records.append(updated)
        return projected, records

    @staticmethod
    def _match_members(declared, old, distributions, rebind_ids, explicit):
        # Reserve deterministic occurrences across the request before considering Source continuity.
        matches = {member: member for member in distributions if member in old}
        if not old:
            return matches
        used = set(matches.values())
        old_by_source = defaultdict(set)
        new_by_source = defaultdict(list)
        for item_id in old.keys() - used:
            for source in old[item_id].sources:
                old_by_source[_coordinates(source)].add(item_id)
        for generated in distributions.keys() - matches.keys():
            distribution = distributions[generated][0]
            if distribution.occurrence_key is None:
                new_by_source[_coordinates(distribution.source)].append(generated)
        coordinate_claims = defaultdict(list)
        for source, members in new_by_source.items():
            prior_ids = old_by_source[source]
            if len(members) == 1 and len(prior_ids) == 1:
                coordinate_claims[next(iter(prior_ids))].append(members[0])
        for item_id, members in coordinate_claims.items():
            if len(members) == 1:
                matches[members[0]] = item_id
                used.add(item_id)

        if explicit:
            by_member = defaultdict(list)
            for generated, (distribution, _, _) in distributions.items():
                source = distribution.source
                if source.member is not None:
                    by_member[source.member].append(generated)
                    by_member[f"{source.accession}#{source.member}"].append(generated)
            for item_id, member in sorted(explicit.items()):
                targets = by_member[member]
                if len(targets) == 1 and matches.get(targets[0]) == item_id:
                    continue
                if len(targets) != 1 or targets[0] in matches or item_id in used:
                    raise OperationError(_diagnostic(
                        ErrorCode.SOURCE_AMBIGUOUS,
                        "An explicit Source mapping must identify one unclaimed member of its prior request",
                        old[item_id], request_key=declared.key,
                    ))
                matches[targets[0]] = item_id
                used.add(item_id)

        remaining = distributions.keys() - matches.keys()
        previous = old.keys() - used
        selected = previous & rebind_ids
        if selected:
            if len(selected) != 1 or len(remaining) != 1:
                raise OperationError(_diagnostic(
                    ErrorCode.SOURCE_AMBIGUOUS,
                    "Select a unique Source replacement or specify explicit member mappings",
                    request_key=declared.key,
                ))
            matches[next(iter(remaining))] = next(iter(selected))
        elif len(old) == 1 and len(previous) == len(remaining) == 1 and (
            declared.provider in {"local", "url"} or declared.output
        ):
            matches[next(iter(remaining))] = next(iter(previous))

        used = set(matches.values())
        if any(
            not all(member in matches for member in members)
            and not old_by_source[source] <= used
            for source, members in new_by_source.items()
        ):
            raise ValidationError("Unclear occurrence correspondence")
        return matches

    @staticmethod
    def _make_member(declared, distribution, generated, path, matched, refresh, result, *, rebind_ids, prior):
        source, evidence = _public_evidence(declared, distribution)
        key = matched.id if matched else generated
        if key in result.distributions:
            raise ValidationError("Duplicate resolved logical occurrence")
        result.distributions[key] = replace(distribution, source=source, evidence=evidence)
        if declared.provider == "local":
            result.local_paths[key] = declared.path
        if matched is None:
            # Source observations describe the distribution. Binding edges declare analysis roles.
            result.transitions[key] = ContentTransition.PIN
            return LogicalInput(key, path, (source,))

        prior_content = matched.content
        if _same_layout(declared, prior):
            path = matched.path
        same_coordinates = any(_coordinates(value) == _coordinates(source) for value in matched.sources)
        if same_coordinates and source.provider == "local":
            # A local Source has no portable path. The old request fingerprint
            # can prove that only the output rule changed.
            plausible_old = (
                replace(declared, placement=None, output=matched.path),
                replace(declared, output=None, placement=None),
            )
            same_coordinates = (
                prior.layout is not None and prior.fingerprint == replace(
                    declared, placement=prior.layout.placement, output=prior.layout.output,
                ).fingerprint
                or any(value.fingerprint == prior.fingerprint for value in plausible_old)
                or (declared.path == matched.path and declared.path == path)
            )
        declared_sha = source.checksums.get("sha256", declared.expected_checksums.get("sha256"))
        new_constraint = any(
            algorithm != "sha256" and not any(
                _coordinates(value) == _coordinates(source) and value.checksums.get(algorithm) == checksum
                for value in matched.sources
            ) for algorithm, checksum in declared.expected_checksums.items()
        )
        comparable_byte_change = (
            (declared_sha is not None and declared_sha != prior_content.sha256)
            or (evidence.size is not None and evidence.size != prior_content.size)
            or any(
                value.bsd_checksum not in {None, source.bsd_checksum}
                for value in matched.sources if _coordinates(value) == _coordinates(source)
            ) and source.bsd_checksum is not None
            or any(
                value.checksums[algorithm] != checksum
                for value in matched.sources if _coordinates(value) == _coordinates(source)
                for algorithm, checksum in source.checksums.items() if algorithm in value.checksums
            )
        )
        if refresh and key not in rebind_ids:
            result.transitions[key] = ContentTransition.REVISE
            return LogicalInput(key, path, (source,), role=matched.role)
        if comparable_byte_change:
            raise OperationError(_diagnostic(
                ErrorCode.CONTENT_CHANGE_REQUIRES_APPROVAL,
                "Current source evidence conflicts with fixed Content",
                matched, request_key=declared.key,
            ))
        if not same_coordinates and declared_sha != prior_content.sha256 and key not in rebind_ids:
            raise OperationError(_diagnostic(
                ErrorCode.SOURCE_AMBIGUOUS,
                "Select whether the changed source must retain or replace fixed Content",
                matched, request_key=declared.key,
            ))
        if not same_coordinates or new_constraint:
            result.transitions[key] = ContentTransition.REBIND
        return LogicalInput(key, path, (source,) if not same_coordinates or new_constraint else matched.sources,
                            prior_content, matched.role)

    def _definition(self, request: PlanRequest) -> _Definition:
        project = request.project
        if project is not None and request.operation in _METADATA_OPERATIONS:
            return self._resolve_intent(request, project)
        snapshot = request.snapshot if project is None else project.snapshot
        if request.operation is PlanOperation.STATUS and project is not None:
            definition = validate_pending(project) or snapshot
            paths = {item.key: item.path for item in project.intent.requests if item.provider == "local"} if (
                project.intent is not None
            ) else {}
            local_paths = _local_members(definition.requests, paths) if definition is not None else {}
            return _Definition(definition, local_paths=local_paths)
        if snapshot is None:
            return _Definition(diagnostics=[
                _diagnostic(ErrorCode.INVALID_SNAPSHOT, "This operation requires a fixed Snapshot")
            ])
        local_paths = {}
        if project is not None and project.intent is not None:
            paths = {item.key: item.path for item in project.intent.requests if item.provider == "local"}
            local_paths = _local_members(snapshot.requests, paths)
        return _Definition(snapshot, local_paths=local_paths)

    def _pending_evidence(self, request, selected, definition):
        if request.operation in {PlanOperation.STATUS, PlanOperation.RESOLVE} or request.policy.offline or not isinstance(
            definition.definition, PendingResolution,
        ):
            return
        groups = {}
        for item in selected.inputs:
            if item.content is None and item.id not in definition.distributions:
                for source in item.sources:
                    if source.provider != "local":
                        groups.setdefault(source.provider, {}).setdefault(source, []).append(item.id)
        for name, sources in sorted(groups.items()):
            try:
                observations = self.providers.get(name).inspect(tuple(sources), policy=request.policy)
            except OperationError as exc:
                definition.diagnostics.append(replace(exc.diagnostic, severity=Severity.WARNING))
                continue
            for observation in observations:
                if observation.status not in {
                    UpstreamStatus.AVAILABLE, UpstreamStatus.LOCATOR_CHANGED, UpstreamStatus.METADATA_CHANGED,
                    UpstreamStatus.CHECKSUM_CHANGED, UpstreamStatus.SIZE_CHANGED, UpstreamStatus.CONTENT_CHANGED,
                }:
                    continue
                for item_id in sources.get(observation.source, ()):
                    current = observation.current
                    if current is None or _coordinates(current.source) != _coordinates(observation.source):
                        continue
                    inherited_bsd = observation.source.bsd_checksum
                    latest_bsd = current.source.bsd_checksum or current.evidence.bsd_checksum
                    known_size = definition.definition.adopted_sizes.get(item_id)
                    if known_size is not None and current.evidence.size not in {None, known_size}:
                        definition.diagnostics.append(Diagnostic(
                            ErrorCode.PENDING_CONFLICT, "An adopted distribution now advertises a different size",
                            logical_input_id=item_id,
                        ))
                        continue
                    if (inherited_bsd is not None and latest_bsd not in {None, inherited_bsd}) or any(
                        value != current.source.checksums.get(algorithm, value)
                        or any(checksum.algorithm == algorithm and checksum.basis in _FRESH_CHECKSUM
                               and checksum.checksum != value for checksum in current.evidence.checksums)
                        for algorithm, value in observation.source.checksums.items()
                    ):
                        definition.diagnostics.append(Diagnostic(
                            ErrorCode.PENDING_CONFLICT, "An adopted source now advertises different bytes",
                            logical_input_id=item_id,
                        ))
                        continue
                    definition.distributions.setdefault(item_id, replace(current, source=observation.source))

    def _lookups(self, request, inputs, result):
        if request.operation in {PlanOperation.PUBLIC_VERIFY, PlanOperation.VERIFY}:
            return {}
        queries = {}
        ids_by_query = {}
        for item in inputs.inputs:
            distribution = result.distributions.get(item.id)
            if result.transitions.get(item.id) is ContentTransition.REBIND:
                continue
            if item.content is not None:
                key = item.content.id
                queries.setdefault(key, StoreQuery(key, content=item.content))
                ids_by_query.setdefault(key, []).append(item.id)
            elif distribution is not None and _evidence_query(distribution.evidence):
                key = f"input:{item.id}"
                queries[key] = StoreQuery(key, source=distribution.source,
                                          evidence=_applicable_evidence(distribution.evidence))
                ids_by_query[key] = [item.id]
        if not queries:
            return {}
        try:
            return {
                item_id: StoreLookup(item_id, lookup.locations, lookup.diagnostics)
                for lookup in self.storage.find(tuple(queries.values()), policy=request.policy)
                for item_id in ids_by_query.get(lookup.key, ())
            }
        except OperationError as exc:
            result.diagnostics.append(exc.diagnostic)
            return {}

    def _workspace(self, request, snapshot, selected):
        if request.operation is PlanOperation.PUBLIC_VERIFY or request.project is None:
            return None
        if self.workspace is None or snapshot is None or self.target(request) != request.project.files.root:
            return request.project.workspace
        snapshot_ids = {item.id for item in snapshot.inputs}
        return self.workspace.inspect(
            request.project.files, snapshot,
            logical_input_ids=tuple(item.id for item in selected.inputs if item.id in snapshot_ids),
            verify=False,
        )

    def _placement(self, request, snapshot, selected, diagnostics, lookups):
        target = self.target(request)
        if request.operation in {PlanOperation.PUBLIC_VERIFY, PlanOperation.VERIFY, PlanOperation.RESOLVE}:
            return None
        if target is None:
            diagnostics.append(_diagnostic(ErrorCode.INVALID_ARGUMENT, "A placement target is required"))
            return None
        if self.materializer is None:
            if selected.inputs:
                diagnostics.append(_diagnostic(ErrorCode.INTERNAL_ERROR, "No materialization service is configured"))
            return None
        placement_request = MaterializationRequest(
            selected, target, snapshot.snapshot_id if snapshot is not None else None,
            mode=getattr(request, "placement_mode", PlacementMode.NORMAL),
            requested_method=getattr(request, "requested_method", None),
            restore_released=request.operation is PlanOperation.RESTORE,
            project=request.project.files if request.project is not None else None,
        )
        try:
            _ = placement_request.write_scope
            plan_with_lookups = getattr(self.materializer, "plan_with_lookups", None)
            if plan_with_lookups is not None:
                return plan_with_lookups(placement_request, policy=request.policy, lookups=lookups)
            return self.materializer.plan(placement_request, policy=request.policy)
        except ValidationError:
            diagnostics.append(_diagnostic(ErrorCode.PATH_CONFLICT, "Placement overlaps protected project paths"))
        except OperationError as exc:
            diagnostics.append(exc.diagnostic)
        return None

    @staticmethod
    def _estimate(request, item, definition, lookup, placement, workspace, expected_before):
        distribution = definition.distributions.get(item.id)
        pending = definition.definition
        adopted_size = pending.adopted_sizes.get(item.id) if isinstance(pending, PendingResolution) else None
        evidence = tuple(
            (source, distribution.evidence if distribution is not None and source == distribution.source
             else DistributionEvidence(size=adopted_size))
            for source in item.sources
        )
        size = item.content.size if item.content is not None else (
            adopted_size if adopted_size is not None else
            distribution.evidence.size if distribution is not None else None
        )
        inferred = _verified_identity(distribution.evidence) if distribution is not None else None
        known = item.content or inferred
        content_key = (f"{known.id}/{known.size}" if known is not None else f"input:{item.id}")
        local_path = definition.local_paths.get(item.id)
        diagnostics = []
        if lookup is not None:
            diagnostics.extend(lookup.diagnostics)
        locations = tuple(sorted((
            location for location in (lookup.locations if lookup else ())
            if location.status in _REUSABLE and _tier_allowed(location.tier, request.policy)
            and location.content is not None
            and (item.content is None or item.content == location.content)
            and (inferred is None or inferred == location.content)
            and (size is None or size == location.content.size)
        ), key=lambda location: (
            location.status is not LookupStatus.VERIFIED_RECORD, location.tier.value, str(location.path),
        )))
        if len({location.content for location in locations}) > 1:
            locations = ()
        rebinding = definition.transitions.get(item.id) is ContentTransition.REBIND
        revision = definition.transitions.get(item.id) is ContentTransition.REVISE
        if request.operation is PlanOperation.PUBLIC_VERIFY:
            action = Acquisition.DOWNLOAD if any(source.provider != "local" for source in item.sources) else (
                Acquisition.BLOCKED
            )
            if action is Acquisition.BLOCKED:
                diagnostics.append(_diagnostic(
                    ErrorCode.LOCAL_CONTENT_REQUIRED, "An input has no independent public source", item,
                    severity=Severity.WARNING,
                ))
        elif request.operation is PlanOperation.VERIFY:
            action = Acquisition.VERIFY
        elif placement is not None and placement.action is PlacementAction.CONFLICT:
            action = Acquisition.BLOCKED
            diagnostics.extend(placement.diagnostics)
            diagnostics.append(_diagnostic(ErrorCode.PATH_CONFLICT, "Placement has a conflicting file", item))
        elif rebinding:
            action = Acquisition.LOCAL if all(source.provider == "local" for source in item.sources) else (
                Acquisition.DOWNLOAD
            )
        elif item.content is not None and (
            (placement is not None and placement.action is PlacementAction.SKIP_RELEASED) or (
                workspace is not None and workspace.released and workspace.path == item.path
                and request.project is not None and ResolutionPlanner.target(request) == request.project.files.root
                and request.operation is not PlanOperation.RESTORE
            )
        ):
            action = Acquisition.RELEASED
        elif (
            not revision
            and item.content is not None
            and (
                placement is not None and placement.action is PlacementAction.KEEP
                or workspace is not None and workspace.path == item.path
                and workspace.availability is Availability.AVAILABLE
                and workspace.verification is Verification.VERIFIED and item.content == expected_before
                and (request.project is not None and ResolutionPlanner.target(request) == request.project.files.root)
            )
        ):
            action = Acquisition.PLACED
        elif locations:
            action = Acquisition.REUSE if locations[0].status is LookupStatus.VERIFIED_RECORD else (
                Acquisition.CONDITIONAL_REUSE
            )
        elif local_path is not None and any(source.provider == "local" for source in item.sources):
            action = Acquisition.LOCAL
        elif any(source.provider != "local" for source in item.sources):
            action = Acquisition.DOWNLOAD
        else:
            action = Acquisition.BLOCKED
            diagnostics.append(_diagnostic(ErrorCode.LOCAL_CONTENT_REQUIRED, "Fixed local bytes are missing", item))
        return InputAssessment(item.id, content_key, size, action, locations, evidence, local_path,
                               tuple(dict.fromkeys(diagnostics)), rebinding, inferred)

    def _scopes(self, request, inputs, definition):
        scopes = []
        target = self.target(request)
        places_inputs = inputs.inputs and target is not None and request.operation not in {
            PlanOperation.PUBLIC_VERIFY, PlanOperation.VERIFY, PlanOperation.STATUS, PlanOperation.RESOLVE,
        }
        if places_inputs:
            scopes.append(WriteScope(target, tuple(item.path for item in inputs.inputs)))
        project = request.project
        if project is not None and request.operation in _METADATA_OPERATIONS and isinstance(
            definition.definition, PendingResolution,
        ):
            files = project.files
            scopes.append(WriteScope(files.root, (files.intent, files.snapshot, files.pending),
                                     purpose=WritePurpose.PROJECT_METADATA))
        if request.operation in _TRANSFER_OPERATIONS and any(
            source.provider != "local" for item in inputs.inputs for source in item.sources
        ):
            identity = str(target) if target is not None else (
                str(project.files.root) if project is not None else "standalone-public"
            )
            token = digest("staging", identity).rsplit(":", 1)[-1][:24]
            scopes.append(WriteScope(self.staging_root, (f".mona-stage-{token}",), recursive=True,
                                     purpose=WritePurpose.STAGING))
            if self.cache_root is not None and request.policy.cache_write_allowed and (
                request.operation is not PlanOperation.PUBLIC_VERIFY
            ):
                scopes.append(WriteScope(self.cache_root, self.cache_write_paths, recursive=True,
                                         purpose=WritePurpose.CONTENT_STORE))
        if places_inputs:
            exact = getattr(request, "placement_mode", PlacementMode.NORMAL) is PlacementMode.STRICT
            placement_root = target.parent if exact else target
            token = digest("placement-staging", str(target)).rsplit(":", 1)[-1][:24]
            scopes.append(WriteScope(
                placement_root, (f".mona-stage-{token}-placement",), recursive=True,
                purpose=WritePurpose.PLACEMENT_STAGING,
            ))
            if not exact:
                scopes.append(WriteScope(
                    target, (".mona/workspace.json", ".mona/placement-transition.json"),
                    purpose=WritePurpose.PROJECT_METADATA,
                ))
        if project is not None:
            project.files.validate_write_scopes(tuple(scopes))
        return tuple(scopes)

    def plan(self, request: PlanRequest) -> ResolutionPlan:
        metadata_operation = getattr(self.providers, "metadata_operation", nullcontext)
        with metadata_operation():
            return self._plan(request)

    def _plan(self, request: PlanRequest) -> ResolutionPlan:
        project = request.project
        snapshot = project.snapshot if project is not None else request.snapshot
        result = self._definition(request)
        definition = result.definition
        diagnostics = result.diagnostics
        concrete = InputSet(())
        selected = frozenset()
        requests = ()
        if definition is not None:
            try:
                definitions = (definition, snapshot) if snapshot is not None and snapshot != definition else (
                    definition,
                )
                selected = select_input_ids(request.scope, *definitions)
                ids = {item.id for item in definition.inputs} & selected
                concrete = project_input_set(definition, ids)
                requests = project_requests(definition.requests, ids)
                if result.adopt and any(
                    action is ContentTransition.REBIND and item_id not in ids
                    for item_id, action in result.transitions.items()
                ):
                    diagnostics.append(_diagnostic(
                        ErrorCode.SOURCE_UNVERIFIED, "The operation omits a proposed Source rebinding",
                    ))
            except (OperationError, ValidationError) as exc:
                diagnostics.append(exc.diagnostic if isinstance(exc, OperationError) else _diagnostic(
                    ErrorCode.TARGET_NOT_FOUND, "A selector did not match the resolved definition",
                ))
        if request.operation is PlanOperation.VERIFY and self.target(request) is None:
            diagnostics.append(_diagnostic(ErrorCode.INVALID_ARGUMENT, "A verification target is required"))

        self._pending_evidence(request, concrete, result)
        try:
            workspace = self._workspace(request, snapshot, concrete)
        except OperationError as exc:
            diagnostics.append(exc.diagnostic)
            workspace = None
        lookups = self._lookups(request, concrete, result)
        placement = self._placement(request, snapshot, concrete, diagnostics, lookups)
        place_by_id = {row.logical_input_id: row for row in placement.placements} if placement else {}
        entries = {row.input_id: row for row in workspace.entries} if (
            workspace is not None and snapshot is not None and workspace.snapshot_id == snapshot.snapshot_id
        ) else {}
        before = {item.id: item for item in snapshot.inputs} if snapshot is not None else {}
        rows = tuple(
            self._estimate(request, item, result, lookups.get(item.id), place_by_id.get(item.id),
                           entries.get(item.id), before[item.id].content if item.id in before else None)
            for item in concrete.inputs
        )
        known_sizes = {item.content.id: item.content.size for item in concrete.inputs if item.content is not None}
        for row in rows:
            expected = row.independently_expected
            if expected is not None and known_sizes.setdefault(expected.id, expected.size) != expected.size:
                diagnostics.append(_diagnostic(
                    ErrorCode.SOURCE_AMBIGUOUS, "Source evidence assigns conflicting sizes to the same SHA-256",
                ))
        for row in rows:
            diagnostics.extend(row.diagnostics)
        if placement is not None:
            forecast, placement_diagnostics = _forecast_placement(placement, rows, request.policy)
            placement = forecast
            diagnostics.extend(placement_diagnostics)
        try:
            write_scopes = self._scopes(request, concrete, result)
        except ValidationError:
            diagnostics.append(_diagnostic(ErrorCode.PATH_CONFLICT, "Planned writes overlap protected paths"))
            write_scopes = ()
        if request.operation in _TRANSFER_OPERATIONS:
            diagnostics.extend(_transfer_diagnostics(request.policy, rows, request.operation))
        changes = self._changes(request, snapshot, workspace, tuple(lookups.values()), selected, diagnostics)
        by_request = {}
        prior_request = {}
        for record in requests:
            for member in record.members:
                by_request.setdefault(member, record.key)
        if snapshot is not None:
            for record in snapshot.requests:
                for member in record.members:
                    prior_request.setdefault(member, record.key)
        planned = [
            PlannedInput(
                item.id, by_request[item.id], item.sources, item.path,
                result.transitions.get(item.id, ContentTransition.RETAIN if item.content else ContentTransition.PIN),
                before[item.id].content if item.id in before else None, item.content, item.role,
            )
            for item in concrete.inputs
        ]
        if result.adopt and definition is not None:
            defined_ids = {item.id for item in definition.inputs}
            planned.extend(
                PlannedInput(
                    item.id, prior_request[item.id], item.sources, item.path,
                    ContentTransition.EXCLUDE, item.content, None, item.role,
                )
                for item in before.values() if item.id in selected and item.id not in defined_ids
            )
        pending = definition if isinstance(definition, PendingResolution) else None
        semantics = PlanSemantics(
            operation=request.operation, scope=request.scope,
            intent_fingerprint=project.intent.fingerprint if project is not None and project.intent is not None
            and request.operation in _METADATA_OPERATIONS else (
                snapshot.intent_fingerprint if snapshot is not None else None
            ),
            base_snapshot_id=snapshot.snapshot_id if snapshot is not None else None,
            pending_id=pending.pending_id if pending is not None else None,
            pending_record_id=pending.record_id if pending is not None else None,
            inputs=tuple(sorted(planned, key=lambda item: item.logical_input_id)),
            bindings=concrete.bindings, write_scopes=write_scopes, selections=concrete.selections,
            requests=requests, target=request.target,
        )
        diagnostics = tuple(dict.fromkeys(diagnostics))
        totals, assessment = _summarize(
            rows, placement, request, changes, diagnostics, pending if result.adopt else None,
            any(scope.purpose is WritePurpose.CONTENT_STORE for scope in write_scopes),
        )
        complete, incomplete = CompletenessStatus.COMPLETE, CompletenessStatus.INCOMPLETE
        selection = complete if definition is not None and not any(
            entry.code in {ErrorCode.TARGET_NOT_FOUND, ErrorCode.INVALID_SELECTION} for entry in diagnostics
        ) else incomplete
        rebinding = {item.logical_input_id for item in planned if item.transition is ContentTransition.REBIND}
        snapshot_status = complete if definition is not None and all(
            item.content is not None for item in definition.inputs
        ) and not any(
            row.action is Acquisition.DOWNLOAD and row.logical_input_id in rebinding for row in rows
        ) else incomplete
        if request.operation is PlanOperation.STATUS and project is not None and project.intent is not None and (
            snapshot is None or project.intent.fingerprint != snapshot.intent_fingerprint
        ):
            snapshot_status = incomplete
        workspace_status = (
            CompletenessStatus.NOT_REQUESTED if request.operation in {
                PlanOperation.PUBLIC_VERIFY, PlanOperation.RESOLVE,
            } else
            complete if all(row.action is Acquisition.PLACED for row in rows) and selection is complete else
            incomplete
        )
        return ResolutionPlan(
            request, semantics, ResolvedInputs(concrete, requests, tuple(result.resolutions)), totals,
            Completeness(selection, snapshot_status, workspace_status),
            changes, placement, diagnostics, assessment,
        )

    def _changes(self, request, snapshot, workspace, lookups, selected, diagnostics) -> tuple[ChangeSet, ...]:
        project = request.project
        comparisons = []
        if project is not None and project.intent is not None and snapshot is not None and (
            request.operation in _METADATA_OPERATIONS or request.operation is PlanOperation.STATUS
        ):
            comparisons.append(DiffRequest(Comparison.INTENT_SNAPSHOT, intent=project.intent, snapshot=snapshot))
        if snapshot is not None and workspace is not None:
            scope = InputScope(False, tuple(
                Selector(SelectorKind.LOGICAL_INPUT, item.id) for item in snapshot.inputs if item.id in selected
            ))
            comparisons.extend((
                DiffRequest(Comparison.SNAPSHOT_WORKSPACE, scope=scope, snapshot=snapshot, workspace=workspace),
                DiffRequest(Comparison.WORKSPACE_STORAGE, scope=scope, snapshot=snapshot,
                            workspace=workspace, reuse=lookups),
            ))
        result = []
        for comparison in comparisons:
            try:
                result.append(self.diff.compare(comparison))
            except OperationError as exc:
                diagnostics.append(exc.diagnostic)
        return tuple(result)


def _forecast_placement(plan, rows, policy):
    index = {row.logical_input_id: row for row in rows}
    placements = []
    acquisition_available = {
        Acquisition.DOWNLOAD, Acquisition.REUSE, Acquisition.CONDITIONAL_REUSE,
        Acquisition.LOCAL, Acquisition.PLACED,
    }
    diagnostics = []
    recoverable = {ErrorCode.CONTENT_MISSING, ErrorCode.UNPINNED_INPUT, ErrorCode.LOCAL_CONTENT_REQUIRED}
    for placement in plan.placements:
        row = index[placement.logical_input_id]
        if row.action is Acquisition.RELEASED:
            placement = replace(placement, action=PlacementAction.SKIP_RELEASED, method=None,
                                additional_bytes=0, location=None, diagnostics=())
        elif placement.action is PlacementAction.UNAVAILABLE and row.action in acquisition_available:
            method = placement.method or PlacementMethod.COPY
            if row.local_path == placement.path and plan.request.project is not None and (
                plan.request.target == plan.request.project.root
            ):
                method = PlacementMethod.EXISTING
            if method is PlacementMethod.COPY and not policy.allow_copy:
                diagnostics.append(Diagnostic(
                    ErrorCode.COPY_DISABLED, "No allowed placement method is available",
                    logical_input_id=row.logical_input_id,
                ))
            placement = replace(
                placement, action=PlacementAction.INSTALL, method=method,
                additional_bytes=(
                    row.size if method is PlacementMethod.COPY else 0 if method is PlacementMethod.EXISTING
                    else placement.additional_bytes
                ),
                location=row.locations[0] if row.locations else None,
                diagnostics=tuple(entry for entry in placement.diagnostics if entry.code not in recoverable),
            )
        elif placement.method is PlacementMethod.COPY and not policy.allow_copy and (
            placement.action in {PlacementAction.INSTALL, PlacementAction.REPAIR}
        ):
            diagnostics.append(Diagnostic(
                ErrorCode.COPY_DISABLED, "The planned copy is disabled", logical_input_id=row.logical_input_id,
            ))
        diagnostics.extend(placement.diagnostics)
        placements.append(placement)
    for missing in index.keys() - {row.logical_input_id for row in placements}:
        diagnostics.append(Diagnostic(
            ErrorCode.RESOLUTION_INCOMPLETE, "No placement assessment was returned", logical_input_id=missing,
        ))
    diagnostics.extend(entry for entry in plan.diagnostics if entry.code not in recoverable)
    return replace(plan, placements=tuple(sorted(placements, key=lambda row: row.logical_input_id))), diagnostics


def _resources(rows, operation, *, network_fallback=True):
    grouped = {}
    for row in rows:
        grouped.setdefault(row.content_key, []).append(row)
    placed, reused, conditional, download = {}, {}, {}, {}
    for key, members in grouped.items():
        size = next((row.size for row in members if row.size is not None), None)
        actions = {row.action for row in members}
        if Acquisition.PLACED in actions:
            placed[key] = size
        elif Acquisition.REUSE in actions:
            reused[key] = size
        elif Acquisition.CONDITIONAL_REUSE in actions:
            conditional[key] = size
        actions = {row.action for row in members if not row.required_source_check}
        if (Acquisition.DOWNLOAD in actions or (network_fallback and Acquisition.CONDITIONAL_REUSE in actions)) and (
            not actions.intersection({Acquisition.PLACED, Acquisition.REUSE, Acquisition.LOCAL})
        ):
            download[key] = size
        for row in members:
            if row.required_source_check and row.action is Acquisition.DOWNLOAD:
                download[(key, tuple(source for source, _ in row.evidence))] = row.size
    if operation in {PlanOperation.STATUS, PlanOperation.RESOLVE}:
        download = {}
    if operation is PlanOperation.PUBLIC_VERIFY:
        download = {
            (source, row.content_key): row.size for row in rows for source, _ in row.evidence
            if source.provider != "local"
        }
    return grouped, placed, reused, conditional, download


def _transfer_diagnostics(policy, rows, operation):
    _, _, _, _, download = _resources(rows, operation, network_fallback=policy.body_download_allowed)
    if not download:
        return ()
    if not policy.body_download_allowed:
        return (_diagnostic(
            ErrorCode.OFFLINE if policy.offline else ErrorCode.DOWNLOAD_DISABLED,
            "The selected inputs require new body transfers",
        ),)
    if policy.max_download_bytes is not None:
        if None in download.values() and not policy.allow_unknown_size:
            return (_diagnostic(ErrorCode.UNKNOWN_SIZE, "A bounded transfer has unknown expected size"),)
        if sum(size for size in download.values() if size is not None) > policy.max_download_bytes:
            return (_diagnostic(ErrorCode.BUDGET_EXCEEDED, "The planned download exceeds the transfer budget"),)
    return ()


def _summarize(rows, placement, request, changes, diagnostics, adopted, cache_writes):
    grouped, placed, reused, conditional, download = _resources(
        rows, request.operation, network_fallback=request.policy.body_download_allowed,
    )
    unique_sizes = tuple(next((item.size for item in members if item.size is not None), None)
                         for members in grouped.values())
    needed = _combine_size(download.values())
    costs = tuple(item.additional_bytes for item in placement.placements
                  if item.action in {PlacementAction.INSTALL, PlacementAction.REPAIR}) if placement else ()
    physical = _combine_size((*costs, *((needed,) if cache_writes else ())))
    # Download staging stays live until verified files can be placed. Reserve
    # space for one concurrent placement temporary file as well.
    cache_stage = tuple(download.values()) if cache_writes else ()
    placement_stage = sum(costs) if None not in costs and placement and (
        placement.request.mode is PlacementMode.STRICT
    ) else None
    temporary = None if needed is None or None in costs else needed + max(
        (placement_stage,) if placement_stage is not None else costs, default=0,
    )
    if temporary is not None:
        temporary = max(temporary, needed + max(cache_stage, default=0))
    conflicts = {entry.logical_input_id or entry.request_key or entry.code for entry in diagnostics if entry.code in {
        ErrorCode.PATH_CONFLICT, ErrorCode.CONTENT_MISMATCH, ErrorCode.SOURCE_AMBIGUOUS,
        ErrorCode.PENDING_CONFLICT, ErrorCode.CONTENT_CHANGE_REQUIRES_APPROVAL,
    }}
    unresolved = sum(change.kind in {ChangeKind.UNRESOLVABLE, ChangeKind.UNPINNED, ChangeKind.CONFLICT}
                     for group in changes for change in group.changes)
    totals = PlanTotals(
        logical_inputs=len(rows), unique_contents=len(grouped),
        total_logical_bytes=_combine_size(item.size for item in rows), total_unique_bytes=_combine_size(unique_sizes),
        materialized_bytes=_combine_size(placed.values()), reusable_bytes=_combine_size(reused.values()),
        conditional_reuse_bytes=_combine_size(conditional.values()),
        new_download_contents=len(download), new_download_bytes=needed,
        additional_storage_bytes=physical, temporary_bytes=temporary,
        unknown_size_inputs=sum(row.size is None for row in rows), unresolved_changes=unresolved,
        blockers=sum(entry.severity is Severity.ERROR for entry in diagnostics),
    )
    return totals, PlanAssessment(rows, len(placed), len(reused), len(conditional), len(conflicts), adopted)


class StrictApproval:
    """Compare approved effects and ceilings with a fresh observation."""

    def issue(self, plan: Plan, *, limits: ApprovalLimits) -> ApprovedResolutionPlan:
        mode, method, rebind_ids, rebind_members = _approved_options(plan.request)
        approval = ApprovedResolutionPlan(
            plan.semantics.id, limits, mode, method, rebind_ids, resolution_evidence_id(plan), rebind_members,
        )
        result = self.validate(approval, current=plan)
        if not result.allowed:
            raise OperationError(result.diagnostics[0])
        return approval

    def validate(self, approval: ApprovedPlan, *, current: Plan) -> ApprovalResult:
        diagnostics = []
        if approval.semantics_id != current.semantics.id:
            diagnostics.append(_diagnostic(ErrorCode.APPROVAL_MISMATCH, "The approved operation has changed"))
        options = (
            (approval.placement_mode, approval.requested_method, approval.rebind_ids, approval.rebind_members)
            if isinstance(approval, ApprovedResolutionPlan) else (PlacementMode.NORMAL, None, (), ())
        )
        if options != _approved_options(current.request):
            diagnostics.append(_diagnostic(ErrorCode.APPROVAL_MISMATCH, "The approved execution options have changed"))
        evidence_id = approval.resolution_evidence_id if isinstance(approval, ApprovedResolutionPlan) else None
        if evidence_id != resolution_evidence_id(current):
            diagnostics.append(_diagnostic(ErrorCode.APPROVAL_MISMATCH, "The approved distribution evidence has changed"))
        if current.totals.blockers:
            diagnostics.append(_diagnostic(ErrorCode.APPROVAL_MISMATCH, "The current plan has blocking diagnostics"))
        for caption, actual, limit in (
            ("download", current.totals.new_download_bytes, approval.limits.max_download_bytes),
            ("additional storage", current.totals.additional_storage_bytes,
             approval.limits.max_additional_storage_bytes),
            ("temporary storage", current.totals.temporary_bytes, approval.limits.max_temporary_bytes),
        ):
            if limit is None:
                continue
            if actual is None:
                diagnostics.append(_diagnostic(ErrorCode.UNKNOWN_SIZE, f"The {caption} estimate is unknown"))
            elif actual > limit:
                diagnostics.append(_diagnostic(ErrorCode.BUDGET_EXCEEDED, f"The {caption} estimate exceeds approval"))
        return ApprovalResult(not diagnostics, tuple(diagnostics))


def _approved_options(request):
    return (
        getattr(request, "placement_mode", PlacementMode.NORMAL),
        getattr(request, "requested_method", None),
        tuple(sorted(getattr(request, "rebind_ids", ()))),
        tuple(sorted(getattr(request, "rebind_members", ()))),
    )


def resolution_evidence_id(plan: Plan) -> str | None:
    """Identify fresh evidence for unpinned members without changing Pending IDs."""
    if not isinstance(plan, ResolutionPlan):
        return None
    unpinned = {item.id for item in plan.resolved.concrete.inputs if item.content is None}
    entries = []
    for row in plan.assessment.inputs:
        if row.logical_input_id not in unpinned:
            continue
        for source, observed in row.evidence:
            evidence = _applicable_evidence(observed)
            bsd = evidence.bsd_checksum or source.bsd_checksum
            if evidence.size is not None or evidence.checksums or evidence.current_version_confirmed or bsd is not None:
                entries.append([
                    row.logical_input_id, source.to_dict(), evidence.size,
                    sorted([value.algorithm, value.checksum] for value in evidence.checksums),
                    evidence.immutable_version, evidence.current_version_confirmed,
                    [bsd.checksum, bsd.blocks] if bsd is not None else None,
                ])
    return digest("resolution-evidence", sorted(entries, key=canonicalize)) if entries else None
