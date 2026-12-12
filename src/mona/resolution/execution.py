"""Execute a freshly validated plan through storage and provider ports."""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
from collections import defaultdict
from collections.abc import Callable
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory

from mona.contracts.common import (
    Completeness,
    CompletenessStatus,
    InputSet,
    WritePurpose,
)
from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError, Severity
from mona.contracts.resolution import (
    ApprovedPlan,
    ContentPin,
    PendingController,
    Plan,
    PlanOperation,
    PlanRequest,
    ProjectView,
    PublicVerificationRequest,
    PublicVerifier,
    SyncResult,
    WorkspaceVerification,
)
from mona.contracts.sources import ChecksumEvidence, DistributionEvidence, EvidenceBasis
from mona.contracts.storage import (
    Cache,
    FileVerification,
    InventoryRequest,
    LocatedContent,
    LookupStatus,
    MaterializationPlan,
    MaterializationResult,
    PlacementAction,
    PlacementConstraints,
    PlacementMode,
    ProjectTransaction,
    StorageTier,
    StoreQuery,
    Transfer,
    TransferRequest,
    TransferStatus,
)
from mona.core.canonical import ValidationError, digest
from mona.core.state import Availability, PlacementMethod, Verification

from .diff import committed_changes
from .planning import (
    Acquisition,
    InputAssessment,
    ResolutionPlan,
    ResolutionPlanner,
    StrictApproval,
    _applicable_evidence,
    resolution_evidence_id,
)
from .scope import project_input_set
from .transfer_budget import TransferByteBudget


@dataclass(slots=True)
class _Group:
    key: object
    members: list[InputAssessment]

    @property
    def representative(self):
        return self.members[0]

    @property
    def size(self) -> int | None:
        return next((row.size for row in self.members if row.size is not None), None)


def _minimum(*values):
    return min((value for value in values if value is not None), default=None)


def _error(code, message, item_id=None, *, severity=Severity.ERROR):
    return Diagnostic(code, message, severity=severity, logical_input_id=item_id)


def _checkpoint(call, *args, scopes):
    # PendingController's Wave 1 surface permits a caller-supplied
    # implementation. The Wave 2C implementation accepts the wider declaration.
    from .pending import PendingController as TransactionalPending

    if isinstance(getattr(call, "__self__", None), TransactionalPending):
        return call(*args, write_scopes=scopes)
    return call(*args)


@contextmanager
def _staging(scope):
    root = scope.root
    if root.resolve(strict=True) != root:
        raise OperationError(_error(ErrorCode.INVALID_PATH, "The staging root changed"))
    directory = root / scope.paths[0]
    try:
        directory.mkdir(mode=0o700)
    except FileExistsError:
        pass
    status = directory.lstat()
    if (
        not stat.S_ISDIR(status.st_mode) or directory.resolve(strict=True) != directory
        or status.st_uid != os.getuid() or stat.S_IMODE(status.st_mode) & 0o077
    ):
        raise OperationError(_error(ErrorCode.INVALID_PATH, "The staging directory is not private"))
    with TemporaryDirectory(prefix="run-", dir=directory) as temporary:
        yield Path(temporary)


class SyncExecutor:
    def __init__(
        self,
        planner: ResolutionPlanner,
        transfer: Transfer,
        *,
        pending: PendingController | None = None,
        cache: Cache | None = None,
        transactions: ProjectTransaction | None = None,
        load_project: Callable[..., ProjectView] | None = None,
        public_verifier: PublicVerifier | None = None,
    ) -> None:
        self.planner = planner
        self.transfer = transfer
        self.pending = pending
        self.cache = cache
        self.transactions = transactions
        self.load_project = load_project
        self.public_verifier = public_verifier
        self.approval = StrictApproval()

    def run(self, request: PlanRequest, *, approval: ApprovedPlan | None = None) -> SyncResult:
        """Plan and execute within one call, without a persisted plan."""
        if approval is not None:
            return self.execute(self.planner.plan(request), approval=approval)
        try:
            request = self._refresh(request)
        except OperationError as exc:
            return SyncResult(Completeness(), request.project, diagnostics=(exc.diagnostic,))
        plan = self.planner.plan(request)
        return self._execute_current(plan, None, list(plan.diagnostics))

    def execute(self, plan: Plan, *, approval: ApprovedPlan | None = None) -> SyncResult:
        try:
            refreshed = self._refresh(plan.request)
            current = self.planner.plan(refreshed)
        except OperationError as exc:
            return SyncResult(plan.completeness, plan.request.project, assessment_changes=plan.changes,
                              diagnostics=(exc.diagnostic,))
        diagnostics = list(current.diagnostics)
        if approval is None:
            if (
                current.semantics.id != plan.semantics.id
                or resolution_evidence_id(current) != resolution_evidence_id(plan)
            ):
                diagnostics.append(_error(ErrorCode.PROJECT_CHANGED, "The planned operation changed before execution"))
        else:
            diagnostics.extend(self.approval.validate(approval, current=current).diagnostics)
        return self._execute_current(current, approval, diagnostics)

    def _execute_current(self, current, approval, diagnostics):
        if any(item.severity is Severity.ERROR for item in diagnostics):
            return self._finish(current, current.request.project, diagnostics)
        if current.request.operation is PlanOperation.STATUS:
            return self._finish(current, current.request.project, diagnostics)
        if current.request.operation is PlanOperation.RESOLVE:
            return self._adopt(current, diagnostics)
        if current.request.operation is PlanOperation.VERIFY:
            return self._verify(current, diagnostics)
        if current.request.operation is PlanOperation.PUBLIC_VERIFY:
            return self._public(current, approval, diagnostics)
        return self._materialize(current, approval, diagnostics)

    def _refresh(self, request: PlanRequest) -> PlanRequest:
        project = request.project
        transactions = self.transactions or getattr(self.pending, "transactions", None)
        if project is None or transactions is None or transactions.revision(project.files) == project.revision:
            return request
        loader = self.load_project
        if loader is None:
            from .pending import load_project

            return replace(request, project=load_project(project.files, transactions))
        return replace(request, project=loader(project.files))

    def _adopt(self, plan, diagnostics):
        project = plan.request.project
        adopted = plan.assessment.adopted
        if adopted is not None:
            try:
                if self.pending is None or project is None:
                    raise OperationError(_error(ErrorCode.INTERNAL_ERROR, "No resolution checkpoint is configured"))
                if any(row.transition.value == "rebind" for row in plan.semantics.inputs):
                    raise OperationError(_error(ErrorCode.SOURCE_UNVERIFIED, "Source rebinding requires verification"))
                project = _checkpoint(self.pending.adopt, project, adopted, scopes=plan.semantics.write_scopes)
            except OperationError as exc:
                diagnostics.append(exc.diagnostic)
        return self._finish(plan, project, diagnostics)

    def _verify(self, plan, diagnostics):
        target = self.planner.target(plan.request)
        project = plan.request.project
        rows = []
        storage = self.planner.storage
        verify_placement = getattr(storage, "verify_placement", None)
        for item in plan.resolved.concrete.inputs:
            location = LocatedContent(target / item.path, StorageTier.WORKSPACE,
                                      LookupStatus.NEEDS_VERIFICATION, item.content)
            try:
                verification = (
                    verify_placement(target, item, policy=plan.request.policy) if verify_placement is not None
                    else storage.verify(location, expected=item.content)
                )
                diagnostics.extend(replace(note, logical_input_id=item.id) for note in verification.diagnostics)
                if verification.verification is not Verification.VERIFIED:
                    measured = verification.measured
                    message = "The placement did not verify against fixed Content"
                    if measured is not None:
                        expected = verification.expected
                        message = (
                            f"Expected {expected.size} bytes and SHA-256 {expected.sha256}. "
                            f"Measured {measured.size} bytes and SHA-256 {measured.sha256}."
                        )
                    diagnostics.append(_error(
                        ErrorCode.CONTENT_MISSING if verification.availability is Availability.MISSING
                        else ErrorCode.CONTENT_MISMATCH, message, item.id,
                    ))
            except OperationError as exc:
                diagnostics.append(replace(exc.diagnostic, logical_input_id=item.id))
                verification = FileVerification(item.content, Availability.UNKNOWN, Verification.UNKNOWN,
                                                diagnostics=(exc.diagnostic,))
            rows.append(WorkspaceVerification(item.id, item.path, verification))
        rows = self._recovery_locations(rows, plan, target, diagnostics)
        complete, incomplete = CompletenessStatus.COMPLETE, CompletenessStatus.INCOMPLETE
        return SyncResult(
            replace(plan.completeness,
                    workspace=complete if all(row.result.availability is Availability.AVAILABLE for row in rows)
                    else incomplete,
                    integrity=incomplete if any(item.severity is Severity.ERROR for item in diagnostics) else complete),
            project, assessment_changes=plan.changes, diagnostics=tuple(dict.fromkeys(diagnostics)), verifications=rows,
        )

    def _recovery_locations(self, rows, plan, target, diagnostics):
        mismatches = {row.logical_input_id: row for row in rows
                      if row.result.verification is Verification.MISMATCH}
        if not mismatches:
            return tuple(rows)
        needed = {row.result.expected.id: row.result.expected for row in mismatches.values()}
        locations = defaultdict(dict)
        for row in rows:
            expected = row.result.expected
            if expected.id in needed and row.result.verification is Verification.VERIFIED:
                path = target / row.path
                locations[expected.id][path] = LocatedContent(
                    path, StorageTier.WORKSPACE, LookupStatus.VERIFIED_RECORD, expected,
                )
        project = plan.request.project
        if project is not None:
            for assessment in plan.assessment.inputs:
                mismatch = mismatches.get(assessment.logical_input_id)
                if mismatch is None or assessment.local_path is None:
                    continue
                expected = mismatch.result.expected
                path = project.files.root / assessment.local_path
                candidate = LocatedContent(path, StorageTier.REGISTERED, LookupStatus.NEEDS_VERIFICATION, expected)
                if path != target / mismatch.path and self._verify_location(candidate, expected, []):
                    locations[expected.id][path] = replace(candidate, status=LookupStatus.VERIFIED_RECORD)
        try:
            queries = tuple(StoreQuery(key, expected) for key, expected in needed.items())
            lookups = self.planner.storage.find(queries, policy=plan.request.policy)
            for lookup in lookups:
                expected = needed[lookup.key]
                for candidate in lookup.locations:
                    if candidate.path not in locations[lookup.key] and self._verify_location(candidate, expected, []):
                        locations[lookup.key][candidate.path] = candidate
        except OperationError as exc:
            diagnostics.append(replace(exc.diagnostic, severity=Severity.WARNING))
        return tuple(
            replace(row, available=tuple(location for path, location in sorted(locations[row.result.expected.id].items())
                                         if path != target / row.path))
            if row.result.verification is Verification.MISMATCH else row for row in rows
        )

    def _public(self, plan, approval, diagnostics):
        if self.public_verifier is None:
            diagnostics.append(_error(ErrorCode.INTERNAL_ERROR, "No independent public verifier is configured"))
            return self._finish(plan, plan.request.project, diagnostics)
        snapshot = plan.request.snapshot or plan.request.project.snapshot
        policy = plan.request.policy
        if approval is not None:
            policy = replace(policy, max_download_bytes=_minimum(
                policy.max_download_bytes, approval.limits.max_download_bytes, approval.limits.max_temporary_bytes,
            ))
        request = PublicVerificationRequest(snapshot, plan.request.scope, policy.max_download_bytes)
        stage_scope = next((scope for scope in plan.semantics.write_scopes if scope.purpose is WritePurpose.STAGING), None)
        verifier = self.public_verifier
        customize = getattr(verifier, "for_execution", None)
        try:
            with ExitStack() as stack:
                if stage_scope is not None:
                    if customize is not None:
                        stage = stack.enter_context(_staging(stage_scope))
                        verifier = customize(policy=policy, staging_parent=stage)
                    elif approval is not None:
                        raise OperationError(_error(
                            ErrorCode.APPROVAL_MISMATCH,
                            "The public verifier cannot accept the approved staging scope",
                        ))
                report = verifier.verify(verifier.plan(request))
        except OperationError as exc:
            diagnostics.append(exc.diagnostic)
            return self._finish(plan, plan.request.project, diagnostics)
        except OSError:
            diagnostics.append(_error(ErrorCode.IO_ERROR, "Public verification could not access isolated staging"))
            return self._finish(plan, plan.request.project, diagnostics)
        diagnostics.extend(report.diagnostics)
        complete = (
            CompletenessStatus.UNKNOWN if report.publicly_restored is None else
            CompletenessStatus.COMPLETE if report.publicly_restored else CompletenessStatus.INCOMPLETE
        )
        return SyncResult(
            replace(plan.completeness, public_restorability=complete), plan.request.project,
            received_bytes=report.received_bytes, assessment_changes=plan.changes, diagnostics=tuple(dict.fromkeys(diagnostics)),
        )

    def _materialize(self, plan: ResolutionPlan, approval, diagnostics):
        policy = plan.request.policy
        project = plan.request.project
        adopted = plan.assessment.adopted
        write_scopes = plan.semantics.write_scopes
        limits = approval.limits if approval is not None else None
        write_checkpoint = project is not None and plan.request.operation in {
            PlanOperation.SYNC, PlanOperation.UPDATE,
        } and (adopted is not None or project.pending is not None)
        if write_checkpoint and self.pending is None:
            diagnostics.append(_error(ErrorCode.INTERNAL_ERROR, "No Pending transaction service is configured"))
            return self._finish(plan, project, diagnostics)
        budget = TransferByteBudget(
            _minimum(policy.max_download_bytes, limits.max_download_bytes if limits else None,
                     limits.max_temporary_bytes if limits else None),
            allow_unknown_size=approval is None and policy.allow_unknown_size,
        )
        rebind, ordinary = _groups(plan)
        materialized = None
        try:
            with ExitStack() as stack:
                stage_scope = next((scope for scope in write_scopes if scope.purpose is WritePurpose.STAGING), None)
                cache_scope = next((scope for scope in write_scopes if scope.purpose is WritePurpose.CONTENT_STORE), None)
                stage = None

                def get_stage():
                    nonlocal stage
                    if stage is None and stage_scope is not None:
                        stage = stack.enter_context(_staging(stage_scope))
                    return stage

                items = {item.id: item for item in plan.resolved.concrete.inputs}
                rebound = self._acquire(plan, rebind, items, get_stage, budget, diagnostics)
                if any(row.logical_input_id not in rebound for group in rebind for row in group.members):
                    return self._finish(plan, project, diagnostics, received=budget.consumed_bytes)
                if write_checkpoint and adopted is not None:
                    # A partial rebind cannot make the complete proposed definition
                    # durable before every changed Source has been verified.
                    required = {entry.logical_input_id for entry in plan.semantics.inputs
                                if entry.transition.value == "rebind"}
                    if required != rebound.keys():
                        raise OperationError(_error(ErrorCode.SOURCE_UNVERIFIED, "Some proposed source changes were unverified"))
                    project = _checkpoint(self.pending.adopt, project, adopted, scopes=write_scopes)
                direct, deferred = self._defer_reuse(plan, ordinary, items, approval)
                acquire = {"staging_scope": stage_scope, "cache_scope": cache_scope if limits is None else None}
                located = self._acquire(plan, direct, items, get_stage, budget, diagnostics, **acquire)
                located.update(rebound)
                cache_bytes = self._publish_cache(located, cache_scope, diagnostics, limits, budget.consumed_bytes) if (
                    policy.allow_copy
                ) else 0
                if write_checkpoint:
                    project = self._pin_pending(project, items, located, write_scopes)
                provisional = {item_id: locations[0] for item_id, locations in deferred.items()}
                first = self._place_scoped(
                    plan, project, located | provisional, diagnostics, limits, cache_bytes, budget.consumed_bytes,
                    candidates=(
                        location for locations in deferred.values() for location in locations
                    ),
                )
                materialized = first
                if deferred:
                    # Only a completed placement establishes the deferred bytes.
                    successful = {
                        row.logical_input_id for row in first.placements
                        if row.action in {PlacementAction.KEEP, PlacementAction.INSTALL, PlacementAction.REPAIR}
                    } if first is not None else set()
                    confirmed = {item_id: provisional[item_id] for item_id in provisional.keys() & successful}
                    failed = provisional.keys() - successful
                    retry = tuple(
                        _Group(group.key, members)
                        for group in ordinary
                        if (members := [row for row in group.members if row.logical_input_id in failed])
                    )
                    if retry:
                        recovered = self._acquire(plan, retry, items, get_stage, budget, diagnostics, **acquire)
                        if policy.allow_copy:
                            cache_bytes += self._publish_cache(
                                recovered, cache_scope, diagnostics, limits, budget.consumed_bytes,
                            )
                        confirmed.update(recovered)
                        retried = self._place_scoped(
                            plan, project, recovered, diagnostics, limits, cache_bytes, budget.consumed_bytes,
                            include_released=False,
                        )
                        materialized = _merge_placements(first, retried)
                    if write_checkpoint:
                        project = self._pin_pending(project, items, confirmed, write_scopes)
        except OperationError as exc:
            diagnostics.append(exc.diagnostic)
        except (OSError, ValidationError):
            diagnostics.append(_error(ErrorCode.IO_ERROR, "The synchronization could not finish safely"))
        return self._finish(plan, project, diagnostics, materialized, budget.consumed_bytes)

    def _pin_pending(self, project, items, located, write_scopes):
        if project.pending is None:
            return project
        pins = tuple(
            ContentPin(item_id, location.content) for item_id, location in sorted(located.items())
            if items[item_id].content is None
        )
        return _checkpoint(self.pending.pin, project, pins, scopes=write_scopes) if pins else project

    def _place_scoped(self, plan, project, located, diagnostics, limits, cache_bytes, staged_bytes, **options):
        transactions = self.transactions or getattr(self.pending, "transactions", None)
        lock = transactions.begin(
            project.files, expected=project.revision, write_scopes=plan.semantics.write_scopes,
        ) if transactions is not None and project is not None else nullcontext()
        with lock:
            return self._place(plan, located, diagnostics, limits, cache_bytes, staged_bytes, **options)

    def _defer_reuse(self, plan, groups, items, approval):
        """Let ordinary placement verify already pinned or independently known bytes."""
        refresh = getattr(self.planner.storage, "revalidate_pool_locations", None)
        if (
            approval is not None or refresh is None or plan.materialization is None
            or plan.materialization.request.mode is not PlacementMode.NORMAL
        ):
            return groups, {}
        indexed = refresh(candidate for group in groups for row in group.members for candidate in row.locations)
        direct, deferred = [], {}
        target = plan.materialization.request.target
        for group in groups:
            if all(row.action is Acquisition.PLACED for row in group.members):
                for row in group.members:
                    item = items[row.logical_input_id]
                    existing = LocatedContent(
                        target / item.path, StorageTier.WORKSPACE, LookupStatus.NEEDS_VERIFICATION, item.content,
                    )
                    pools = tuple(indexed[candidate] for candidate in row.locations if candidate in indexed)
                    deferred[item.id] = (existing, *pools)
                continue
            row = group.representative
            content = items[row.logical_input_id].content or row.independently_expected
            if content is None or any(
                row.action is Acquisition.PLACED
                or (items[row.logical_input_id].content or row.independently_expected) != content
                for row in group.members
            ):
                direct.append(group)
                continue
            candidates = tuple(dict.fromkeys(
                location for row in group.members for candidate in row.locations
                if (location := indexed.get(candidate) if candidate.tier is StorageTier.SHARED_POOL else candidate)
                is not None
                and location.tier in {StorageTier.PRIVATE_CACHE, StorageTier.SHARED_POOL}
                and location.status not in {LookupStatus.MISSING, LookupStatus.UNAVAILABLE}
            ))
            if not candidates or any(
                self.planner.storage.evidence_from_pin(request, content=content) is not True
                for request in _fresh_evidence_requests(group, items, candidates[0])
            ):
                direct.append(group)
                continue
            deferred.update((row.logical_input_id, candidates) for row in group.members)
        return tuple(direct), deferred

    def _acquire(
        self, plan, groups, items, get_stage, budget, diagnostics, *, staging_scope=None, cache_scope=None,
    ):
        policy = plan.request.policy
        located = {}
        remote = []
        failures = {}
        storage = self.planner.storage
        batch_verifier = getattr(storage, "verifier_for", None)
        verify = batch_verifier(
            candidate for group in groups for row in group.members for candidate in row.locations
        ) if batch_verifier is not None else None
        for group in groups:
            location = self._reuse(plan, group, items, diagnostics, verify=verify)
            if location is not None:
                accepted, remaining_group = _accept_fresh_evidence(storage, group, items, location)
                located.update((row.logical_input_id, location) for row in accepted)
                if not remaining_group.members:
                    continue
                group = remaining_group
            possibilities = {}
            expected = next((items[row.logical_input_id].content or row.independently_expected
                             for row in group.members
                             if items[row.logical_input_id].content is not None
                             or row.independently_expected is not None), None)
            for row in group.members:
                for source, evidence in row.evidence:
                    if source.provider != "local":
                        possibilities.setdefault(source, evidence)
            if not possibilities:
                diagnostics.append(_error(ErrorCode.LOCAL_CONTENT_REQUIRED, "The local input is unavailable",
                                          group.representative.logical_input_id))
            elif not policy.body_download_allowed:
                diagnostics.extend(_error(
                    ErrorCode.OFFLINE if policy.offline else ErrorCode.DOWNLOAD_DISABLED,
                    "An input could not be reused under this execution policy", row.logical_input_id,
                ) for row in group.members)
            else:
                remote.append((group, expected, iter(possibilities.items())))
        if not remote:
            return located
        stage = get_stage()
        if stage is None:
            diagnostics.append(_error(ErrorCode.CONTENT_MISSING, "No reusable Content or authorized staging is available"))
            return located
        metadata_operation = getattr(self.planner.providers, "metadata_operation", nullcontext)
        while remote:
            with metadata_operation():
                remaining, transfers = self._transfers(plan, remote, stage, diagnostics, failures)
            if not transfers:
                break
            known = [request.expected.size if request.expected is not None else request.evidence.size
                     for request in transfers]
            limit = budget.limit
            if limit is not None and sum(size for size in known if size is not None) > limit - budget.consumed_bytes:
                diagnostics.append(_error(ErrorCode.BUDGET_EXCEEDED, "Remaining transfers would exceed the operation budget"))
                break
            before = budget.consumed_bytes
            try:
                storage = self.planner.storage
                if cache_scope is not None and hasattr(storage, "acquire_into_store"):
                    acquired = storage.acquire_into_store(
                        transfers, policy=policy, budget=budget, staging_scope=staging_scope, cache_scope=cache_scope,
                    )
                    outcomes = tuple(row.result for row in acquired)
                    stored = {row.result.key: row for row in acquired}
                else:
                    outcomes = self.transfer.acquire(tuple(transfers), policy=policy, budget=budget)
                    stored = {}
            except OperationError as exc:
                diagnostics.append(exc.diagnostic)
                break
            if sum(outcome.received_bytes for outcome in outcomes) != budget.consumed_bytes - before:
                diagnostics.append(_error(ErrorCode.TRANSFER_FAILED, "Transfer results disagree with body-byte accounting"))
                break
            if limit is not None and budget.consumed_bytes > limit:
                diagnostics.append(_error(ErrorCode.BUDGET_EXCEEDED, "The transfer byte budget was exceeded"))
                break
            indexed = defaultdict(list)
            for outcome in outcomes:
                indexed[outcome.key].append(outcome)
            remote = []
            for request in transfers:
                group, expected, choices = remaining[request.key]
                outcome = indexed[request.key][0] if len(indexed[request.key]) == 1 else None
                measured = self._transfer_result(
                    group, request, outcome, diagnostics, stored=stored.get(request.key),
                )
                if measured is not None:
                    accepted, remaining_group = _accept_fresh_evidence(storage, group, items, measured)
                    located.update((row.logical_input_id, measured) for row in accepted)
                    if remaining_group.members:
                        failures[group.key] = _error(
                            ErrorCode.CONTENT_MISMATCH, "The acquired bytes disagree with current Source evidence",
                        )
                        remote.append((remaining_group, expected, choices))
                else:
                    if outcome is not None and outcome.diagnostics:
                        failures[group.key] = outcome.diagnostics[-1]
                    remote.append((group, expected, choices))
        return located

    def _reuse(self, plan, group, items, diagnostics, *, verify=None):
        target = self.planner.target(plan.request)
        for row in group.members:
            item = items[row.logical_input_id]
            if row.required_source_check and any(source.provider != "local" for source, _ in row.evidence):
                continue
            if row.action is Acquisition.PLACED:
                candidate = LocatedContent(target / item.path, StorageTier.WORKSPACE,
                                           LookupStatus.NEEDS_VERIFICATION, item.content)
                if self._verify_location(candidate, item.content, diagnostics):
                    return candidate
            if row.local_path is not None and plan.request.project is not None:
                try:
                    local = self._local(plan, row, item.content)
                except OperationError as exc:
                    diagnostics.append(exc.diagnostic)
                    local = None
                except (OSError, ValidationError):
                    local = None
                if local is not None:
                    return local
            for candidate in (() if row.required_source_check else row.locations):
                if self._verify_location(candidate, item.content or candidate.content, diagnostics, verify=verify):
                    return candidate
        return None

    def _verify_location(self, candidate, expected, diagnostics, *, verify=None):
        verify = verify or self.planner.storage.verify
        try:
            result = verify(candidate, expected=expected)
        except OperationError as exc:
            diagnostics.append(replace(exc.diagnostic, severity=Severity.WARNING))
            return False
        if (
            result.expected == expected and result.availability is Availability.AVAILABLE
            and result.verification is Verification.VERIFIED and result.measured in {None, expected}
        ):
            return True
        diagnostics.extend(replace(item, severity=Severity.WARNING) for item in result.diagnostics)
        return False

    def _local(self, plan, row, expected):
        files = plan.request.project.files
        inventory = self.planner.storage.inventory(InventoryRequest(files.root, (row.local_path,)))
        observed = [entry.content for entry in inventory.entries if entry.path == row.local_path]
        if len(observed) != 1 or (expected is not None and observed[0] != expected):
            return None
        checksums = {value.algorithm: value.checksum for _, evidence in row.evidence for value in evidence.checksums}
        if "sha256" in checksums and observed[0].sha256 != checksums["sha256"]:
            raise OperationError(_error(ErrorCode.CONTENT_MISMATCH, "Local bytes disagree with the declared SHA-256",
                                        row.logical_input_id))
        if row.size is not None and observed[0].size != row.size:
            raise OperationError(_error(ErrorCode.CONTENT_MISMATCH, "Local bytes disagree with the adopted size",
                                        row.logical_input_id))
        path = files.root / row.local_path
        if "md5" in checksums and not _local_checksums_match(path, observed[0], checksums["md5"]):
            raise OperationError(_error(ErrorCode.CONTENT_MISMATCH, "Local bytes disagree with the declared MD5",
                                        row.logical_input_id))
        return LocatedContent(path, StorageTier.REGISTERED, LookupStatus.VERIFIED_RECORD, observed[0])

    def _transfers(self, plan, pending, stage, diagnostics, failures):
        from uuid import uuid4

        remaining, requests = {}, []
        for group, expected, choices in pending:
            for source, evidence in choices:
                try:
                    locations = self.planner.providers.get(source.provider).locate(source, policy=plan.request.policy)
                except OperationError as exc:
                    diagnostics.append(replace(exc.diagnostic, severity=Severity.WARNING))
                    continue
                if locations:
                    break
            else:
                failure = failures.get(group.key)
                diagnostics.extend(
                    replace(failure, logical_input_id=row.logical_input_id) if failure is not None else
                    _error(ErrorCode.SOURCE_UNAVAILABLE, "No working locator remains for the input", row.logical_input_id)
                    for row in group.members
                )
                continue
            # Nonces are operation-local and never enter portable identities.
            token = uuid4().hex
            declared = {entry.algorithm: entry for entry in _applicable_evidence(evidence).checksums}
            for row in group.members:
                for _, independent in row.evidence:
                    for entry in independent.checksums:
                        if entry.basis in {EvidenceBasis.CURRENT_UPSTREAM, EvidenceBasis.USER_EXPECTATION,
                                          EvidenceBasis.MEASURED_BYTES}:
                            declared.setdefault(entry.algorithm, entry)
            for algorithm, checksum in source.checksums.items():
                declared.setdefault(algorithm, ChecksumEvidence(algorithm, checksum, EvidenceBasis.USER_EXPECTATION))
            evidence = DistributionEvidence(
                group.size if evidence.size is None else evidence.size, tuple(declared.values()),
                evidence.immutable_version, evidence.current_version_confirmed, evidence.bsd_checksum,
            )
            key = digest("transfer", group.representative.logical_input_id)
            requests.append(TransferRequest(key, source, locations, stage / token, expected, evidence))
            remaining[key] = (group, expected, choices)
        return remaining, requests

    def _transfer_result(self, group, request, result, diagnostics, *, stored=None):
        if result is not None:
            diagnostics.extend(replace(item, severity=Severity.WARNING) for item in result.diagnostics)
        if result is None or result.source != request.source or result.status is not TransferStatus.COMPLETE:
            return None
        content = result.content
        if (
            request.expected is not None and request.expected != content
            or request.evidence.size is not None and request.evidence.size != content.size
            or request.source.checksums.get("sha256", content.sha256) != content.sha256
        ):
            diagnostics.append(_error(ErrorCode.CONTENT_MISMATCH, "Transferred Content differs from the plan",
                                      group.representative.logical_input_id, severity=Severity.WARNING))
            return None
        location = stored.location if stored is not None else None
        identity = getattr(stored, "publication_identity", None)
        if location is None:
            location = LocatedContent(request.staging_path, StorageTier.STAGING, LookupStatus.VERIFIED_RECORD, content)
        matches_publication = getattr(self.cache, "matches_publication", None)
        if (
            identity is not None and matches_publication is not None and location.content == content
            and matches_publication(location, identity)
        ):
            return location
        if self._verify_location(location, content, diagnostics):
            return location
        return None

    def _publish_cache(self, located, scope, diagnostics, limits, staged_bytes):
        if scope is None or self.cache is None:
            return 0
        published = {}
        allocated = 0
        for item_id, location in located.items():
            if location.tier is not StorageTier.STAGING:
                continue
            content = location.content
            if content not in published:
                try:
                    with self.cache.writer(StoreQuery(content.id, content=content)) as writer:
                        existing = writer.existing
                        if existing is not None and self._verify_location(existing, content, diagnostics):
                            published[content] = existing
                        else:
                            if not scope.permits(writer.staging_path):
                                raise OperationError(_error(
                                    ErrorCode.INVALID_PATH, "Cache staging is outside the approved write scope",
                                ))
                            if limits is not None and (
                                limits.max_additional_storage_bytes is not None
                                and allocated + content.size > limits.max_additional_storage_bytes
                                or limits.max_temporary_bytes is not None
                                and staged_bytes + content.size > limits.max_temporary_bytes
                            ):
                                raise OperationError(_error(
                                    ErrorCode.BUDGET_EXCEEDED, "Cache publication exceeds the approved space",
                                ))
                            shutil.copyfile(location.path, writer.staging_path, follow_symlinks=False)
                            allocated += content.size
                            committed = writer.commit(content)
                            if not scope.permits(committed.path) or committed.content != content:
                                raise OperationError(_error(
                                    ErrorCode.INVALID_PATH, "Cache writer returned an unexpected completed object",
                                ))
                            published[content] = committed
                except (OperationError, OSError) as exc:
                    diagnostic = exc.diagnostic if isinstance(exc, OperationError) else _error(
                        ErrorCode.IO_ERROR, "The verified transfer could not be published to the cache",
                    )
                    diagnostics.append(replace(diagnostic, severity=Severity.WARNING))
                    continue
            located[item_id] = published[content]
        return allocated

    def _place(
        self, plan, located, diagnostics, limits, cache_bytes, staged_bytes, *,
        candidates=(), include_released=True,
    ):
        if plan.materialization is None or self.planner.materializer is None:
            return None
        request = plan.materialization.request
        released = {
            row.logical_input_id for row in plan.assessment.inputs if row.action is Acquisition.RELEASED
        } if include_released else set()
        ids = {item.id for item in request.inputs.inputs}
        covered = located.keys() | released
        if request.mode is PlacementMode.STRICT and ids != covered:
            diagnostics.append(_error(ErrorCode.CONTENT_MISSING, "Strict placement requires the full selection"))
            return None
        if not covered:
            return None
        projected = project_input_set(request.inputs, ids & covered)
        pinned = InputSet(
            tuple(replace(item, content=located[item.id].content) if item.id in located else item
                  for item in projected.inputs),
            projected.selections, projected.bindings,
        )
        request = replace(request, inputs=pinned)
        materializer = self.planner.materializer
        scoped = getattr(self.planner.storage, "materializer_for", None)
        if scoped is not None:
            materializer = scoped((*located.values(), *candidates))
        current = materializer.plan(request, policy=plan.request.policy)
        diagnostics.extend(current.diagnostics)
        forecast = {placement.logical_input_id: placement for placement in plan.materialization.placements}
        placements = []
        seen = set()
        for placement in current.placements:
            item_id = placement.logical_input_id
            expected = forecast.get(item_id)
            if expected is None or item_id in seen or expected.path != placement.path or item_id not in covered:
                raise OperationError(_error(ErrorCode.PATH_CONFLICT, "Materializer returned a different destination"))
            seen.add(item_id)
            location = located.get(item_id)
            if expected.action is PlacementAction.SKIP_RELEASED:
                placement = replace(placement, action=PlacementAction.SKIP_RELEASED, method=None,
                                    additional_bytes=0, location=None, diagnostics=())
            elif location is not None and placement.action is PlacementAction.UNAVAILABLE:
                method = placement.method or expected.method or PlacementMethod.COPY
                if location.path == request.target / placement.path:
                    action, method, size = PlacementAction.KEEP, PlacementMethod.EXISTING, 0
                else:
                    action = PlacementAction.INSTALL
                    size = placement.additional_bytes
                    if method is PlacementMethod.COPY:
                        size = location.content.size
                placement = replace(placement, action=action, method=method, location=location,
                                    content=location.content, additional_bytes=size,
                                    diagnostics=tuple(item for item in placement.diagnostics if item.code not in {
                                        ErrorCode.CONTENT_MISSING, ErrorCode.UNPINNED_INPUT,
                                    }))
            elif (
                location is not None and placement.action is PlacementAction.CONFLICT
                and location.path == request.target / placement.path
                and placement.content == location.content
                and self._verify_location(location, location.content, diagnostics)
            ):
                placement = replace(placement, action=PlacementAction.KEEP, method=PlacementMethod.EXISTING,
                                    location=location, additional_bytes=0, diagnostics=())
            elif location is not None and placement.action in {PlacementAction.INSTALL, PlacementAction.REPAIR}:
                placement = replace(placement, location=location)
            if placement.action is PlacementAction.CONFLICT:
                diagnostics.append(_error(ErrorCode.PATH_CONFLICT, "The placement target conflicts", item_id))
            if placement.method is PlacementMethod.COPY and not plan.request.policy.allow_copy:
                raise OperationError(_error(ErrorCode.COPY_DISABLED, "The final placement would require a copy", item_id))
            if placement.method is PlacementMethod.SYMLINK and placement.location is not None and (
                placement.location.tier is StorageTier.STAGING
            ):
                raise OperationError(_error(ErrorCode.PRIVACY_RESTRICTION, "A placement cannot link to temporary staging",
                                            item_id))
            placements.append(placement)
        if seen != ids & covered:
            raise OperationError(_error(ErrorCode.RESOLUTION_INCOMPLETE, "The materializer omitted planned placements"))
        if request.mode is PlacementMode.STRICT and any(
            row.action in {PlacementAction.CONFLICT, PlacementAction.UNAVAILABLE, PlacementAction.SKIP_RELEASED}
            for row in placements
        ):
            diagnostics.append(_error(ErrorCode.CONTENT_MISSING, "Strict placement could not place the full selection"))
            return None
        add_cap = limits.max_additional_storage_bytes if limits else None
        temp_cap = limits.max_temporary_bytes if limits else None
        constraints = PlacementConstraints(
            tuple(scope for scope in plan.semantics.write_scopes if scope.purpose is not WritePurpose.STAGING),
            max(0, add_cap - cache_bytes) if add_cap is not None else None,
            max(0, temp_cap - staged_bytes) if temp_cap is not None else None,
        )
        costs = [row.additional_bytes for row in placements
                 if row.action in {PlacementAction.INSTALL, PlacementAction.REPAIR}]
        if limits is not None and (
            (add_cap is not None and (None in costs or sum(costs) > constraints.max_additional_storage_bytes))
            or (temp_cap is not None and (None in costs or max(costs, default=0) > constraints.max_temporary_bytes))
        ):
            raise OperationError(_error(ErrorCode.BUDGET_EXCEEDED, "Final placement exceeds the approved space"))
        return materializer.materialize(
            MaterializationPlan(request, tuple(placements), current.diagnostics),
            policy=plan.request.policy, constraints=constraints,
        )

    @staticmethod
    def _finish(plan, project, diagnostics, materialization=None, received=0):
        complete, incomplete = CompletenessStatus.COMPLETE, CompletenessStatus.INCOMPLETE
        snapshot = plan.completeness.snapshot
        if project is not None and plan.request.operation in {PlanOperation.SYNC, PlanOperation.UPDATE}:
            snapshot = complete if (
                project.pending is None and project.snapshot is not None and project.intent is not None
                and project.snapshot.intent_fingerprint == project.intent.fingerprint
            ) else incomplete
        workspace = plan.completeness.workspace
        unplaced = None
        if materialization is not None:
            diagnostics.extend(materialization.diagnostics)
            diagnostics.extend(note for row in materialization.placements for note in row.diagnostics)
        if plan.materialization is not None:
            expected = {row.logical_input_id for row in plan.materialization.placements}
            released = {row.logical_input_id for row in plan.materialization.placements
                        if row.action is PlacementAction.SKIP_RELEASED}
            materialized = {
                row.logical_input_id for row in materialization.placements
                if row.action in {PlacementAction.KEEP, PlacementAction.INSTALL, PlacementAction.REPAIR}
            } if materialization is not None else set()
            unplaced = len(expected - materialized - released)
            workspace = complete if materialized == expected and (
                materialization is None or materialization.complete
            ) else incomplete
        return SyncResult(
            replace(plan.completeness, snapshot=snapshot, workspace=workspace),
            project, materialization, received,
            changes=committed_changes(plan.request.project, project, materialization),
            diagnostics=tuple(dict.fromkeys(diagnostics)),
            assessment_changes=plan.changes,
            unplaced_inputs=unplaced,
        )


def _merge_placements(first, retried):
    if first is None or retried is None:
        return retried or first
    by_id = {row.logical_input_id: row for row in (*first.placements, *retried.placements)}
    rows = tuple(by_id[item_id] for item_id in sorted(by_id))
    complete = all(row.action not in {PlacementAction.CONFLICT, PlacementAction.UNAVAILABLE} for row in rows)
    return MaterializationResult(rows, complete, (*first.diagnostics, *retried.diagnostics))


def _local_checksums_match(path, content, md5):
    if path.resolve(strict=True) != path:
        raise OperationError(_error(ErrorCode.INVALID_PATH, "The declared local source is an indirect path"))
    file_sha, file_md5 = hashlib.sha256(), hashlib.md5(usedforsecurity=False)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise OperationError(_error(ErrorCode.INVALID_PATH, "The local source is not a regular file"))
        size = 0
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            size += len(chunk)
            file_sha.update(chunk)
            file_md5.update(chunk)
        return size == content.size and file_sha.hexdigest() == content.sha256 and file_md5.hexdigest() == md5


def _fresh_evidence_requests(group, items, location):
    for row in group.members:
        if items[row.logical_input_id].content is not None:
            continue
        for source, raw_evidence in row.evidence:
            evidence = _applicable_evidence(raw_evidence)
            if (
                source.checksums or source.bsd_checksum is not None or evidence.checksums
                or evidence.bsd_checksum is not None or evidence.size is not None
            ):
                yield TransferRequest(row.logical_input_id, source, (), location.path, evidence=evidence)


def _accept_fresh_evidence(storage, group, items, location):
    """Apply every unpinned member's Source constraints to a verified byte candidate."""
    requests = tuple(_fresh_evidence_requests(group, items, location))
    checks = []
    satisfied = set()
    for request in requests:
        verdict = storage.evidence_from_pin(request, content=location.content)
        if verdict is True:
            satisfied.add(request.key)
        elif verdict is None:
            checks.append(request)
    checks = tuple(request for request in checks if request.key not in satisfied)
    try:
        matches = storage.verify_evidence(location.path, checks, expected=location.content) if checks else ()
    except OperationError:
        matches = (False,) * len(checks)
    satisfied.update(request.key for request, match in zip(checks, matches, strict=True) if match)
    missing = {request.key for request in requests} - satisfied
    return (
        [row for row in group.members if row.logical_input_id not in missing],
        _Group(group.key, [row for row in group.members if row.logical_input_id in missing]),
    )


def _groups(plan):
    groups = {}
    rebind = {}
    for row in plan.assessment.inputs:
        if row.action in {Acquisition.RELEASED, Acquisition.BLOCKED, Acquisition.VERIFY}:
            continue
        target = rebind if row.required_source_check else groups
        key = (row.content_key, tuple(source for source, _ in row.evidence)) if row.required_source_check else (
            row.content_key
        )
        target.setdefault(key, _Group(key, [])).members.append(row)
    return tuple(rebind.values()), tuple(groups.values())
