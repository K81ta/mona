"""Compose project resolution, storage and upstream services for applications."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Self

from mona.contracts.common import ExecutionPolicy, InputScope, ProjectFiles
from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError
from mona.contracts.resolution import (
    ApprovalLimits,
    ChangeSet,
    DiffRequest,
    PlanOperation,
    ProjectView,
    SyncResult,
)
from mona.contracts.storage import (
    LocatedContent,
    LookupStatus,
    PlacementMode,
    ReleasePlan,
    StorageTier,
)
from mona.core.snapshot import Snapshot
from mona.core.state import PlacementMethod, WorkspaceState
from mona.resolution.diff import UnifiedDiffEngine
from mona.resolution.execution import SyncExecutor
from mona.resolution.pending import PendingController, load_project
from mona.resolution.planning import (
    ApprovedResolutionPlan,
    ResolutionPlan,
    ResolutionPlanner,
    ResolutionPlanRequest,
)
from mona.resolution.scope import select_input_ids
from mona.resolution.upstream import UpstreamInspector, UpstreamReport
from mona.resolution.verification import IndependentPublicVerifier
from mona.sources.registry import default_registry
from mona.storage.service import CACHE_WRITE_PATHS, StorageService

from .approval import ApprovalStore

_DEFAULT_SCOPE = InputScope()
_DEFAULT_POLICY = ExecutionPolicy()


class ExecutionEngine:
    def __init__(
        self,
        root: Path,
        *,
        providers=None,
        storage: StorageService | None = None,
        staging_root: Path | None = None,
        public_providers=None,
        transfer=None,
        provider_transport=None,
        approval_root: Path | None = None,
    ) -> None:
        self.files = ProjectFiles(root.resolve())
        self.storage = storage if storage is not None else StorageService(transfer=transfer)
        retry = getattr(self.storage.transfer, "retry", None)
        self.transactions = self.storage.transaction
        self.pending = PendingController(self.transactions)
        self._owned_providers = []
        if providers is None:
            providers = default_registry(transport=provider_transport, retry=retry)
            self._owned_providers.append(providers)
        if public_providers is None:
            public_providers = default_registry(transport=provider_transport, public_only=True, retry=retry)
            self._owned_providers.append(public_providers)
        self.providers = providers
        self.public_verifier = IndependentPublicVerifier(public_providers, self.storage.transfer)
        self._diff = UnifiedDiffEngine()
        self._upstream = UpstreamInspector(providers, diff_engine=self._diff)
        cache = self.storage.cache
        self.planner = ResolutionPlanner(
            providers, self.storage, materializer=self.storage.materializer, workspace=self.storage.workspace,
            diff=self._diff, staging_root=staging_root, cache_root=cache.root if cache.writable else None,
            cache_write_paths=CACHE_WRITE_PATHS,
        )
        self.executor = SyncExecutor(
            self.planner, self.storage.transfer, pending=self.pending, cache=cache,
            transactions=self.transactions, public_verifier=self.public_verifier,
        )
        self._approval_root = approval_root or _default_approval_root()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        for provider in self._owned_providers:
            provider.close()
        self._owned_providers.clear()

    def load_project(self, *, recover: bool = False) -> ProjectView:
        if recover:
            self.storage.recover(self.files)
        return load_project(self.files, self.transactions)

    def _request(
        self,
        operation: PlanOperation,
        *,
        project: ProjectView | None = None,
        snapshot: Snapshot | None = None,
        target: Path | None = None,
        scope: InputScope = _DEFAULT_SCOPE,
        policy: ExecutionPolicy = _DEFAULT_POLICY,
        mode: PlacementMode = PlacementMode.NORMAL,
        method: PlacementMethod | None = None,
        rebind_ids: tuple[str, ...] = (),
        rebind_members: tuple[tuple[str, str], ...] = (),
        recover: bool = False,
    ) -> ResolutionPlanRequest:
        if project is None and snapshot is None:
            project = self.load_project(recover=recover)
        if target is not None:
            target = target.absolute()
        elif snapshot is not None and operation is not PlanOperation.PUBLIC_VERIFY:
            target = self.files.root
        return ResolutionPlanRequest(
            operation, policy, scope, project, snapshot, target, mode, method, rebind_ids, rebind_members,
        )

    def plan(self, operation: PlanOperation = PlanOperation.SYNC, **options) -> ResolutionPlan:
        return self.planner.plan(self._request(operation, **options))

    def execute(
        self, operation: PlanOperation = PlanOperation.SYNC, *, approval_id: str | None = None, **options,
    ) -> SyncResult:
        recover = operation not in {PlanOperation.STATUS, PlanOperation.VERIFY, PlanOperation.PUBLIC_VERIFY}
        request = self._request(operation, recover=recover, **options)
        return self._execute(request, approval_id)

    def _execute(self, request: ResolutionPlanRequest, approval_id: str | None) -> SyncResult:
        approval = self._approvals(request).load(approval_id) if approval_id is not None else None
        return self.executor.run(request, approval=approval)

    def approve(self, plan: ResolutionPlan, *, limits: ApprovalLimits) -> ApprovedResolutionPlan:
        approval = self.executor.approval.issue(plan, limits=limits)
        self._approvals(plan.request).save(plan, approval)
        return approval

    def _approvals(self, request) -> ApprovalStore:
        root = self._approval_root if request.project is None else request.project.files.root / ".mona" / "approvals"
        return ApprovalStore(root)

    def status(self, **options) -> ResolutionPlan:
        return self.plan(PlanOperation.STATUS, **options)

    def resolve(self, **options) -> SyncResult:
        return self.execute(PlanOperation.RESOLVE, **options)

    def _resume_request(self, *, recover: bool = False, **options) -> ResolutionPlanRequest:
        request = self._request(PlanOperation.SYNC, recover=recover, **options)
        if request.snapshot is not None:
            raise OperationError(Diagnostic(ErrorCode.INVALID_ARGUMENT, "Resume requires a project."))
        if request.project.pending is None:
            raise OperationError(Diagnostic(ErrorCode.PENDING_MISSING, "There is no adopted resolution to resume."))
        return request

    def plan_resume(self, **options) -> ResolutionPlan:
        return self.planner.plan(self._resume_request(**options))

    def resume(self, *, approval_id: str | None = None, **options) -> SyncResult:
        return self._execute(self._resume_request(recover=True, **options), approval_id)

    def verify(self, *, public: bool = False, **options) -> SyncResult:
        return self.execute(PlanOperation.PUBLIC_VERIFY if public else PlanOperation.VERIFY, **options)

    def repair(
        self, *, scope: InputScope, backup: str, source: Path | None = None, dry_run: bool = False,
        policy: ExecutionPolicy = _DEFAULT_POLICY,
    ):
        project = self.load_project(recover=not dry_run)
        snapshot = self._snapshot(project)
        selected = select_input_ids(scope, snapshot)
        if len(selected) != 1:
            raise OperationError(Diagnostic(ErrorCode.INVALID_ARGUMENT, "Repair requires exactly one logical input."))
        if not policy.allow_copy:
            raise OperationError(Diagnostic(ErrorCode.COPY_DISABLED, "Repair requires making a verified copy."))
        item_id, = selected
        item = next(row for row in snapshot.inputs if row.id == item_id)
        workspace = self.storage.workspace
        if dry_run:
            workspace.plan_restore(project.files, snapshot, item_id, backup=backup)
        if source is not None:
            local_paths = {source}
        else:
            keys = {record.key for record in snapshot.requests if item_id in record.members}
            declarations = project.intent.requests if project.intent is not None else ()
            local_paths = {project.files.root / request.path for request in declarations
                           if request.provider == "local" and request.key in keys}
        change = workspace.diagnose_change(
            project.files, snapshot, item_id, policy=policy, rediscovered=tuple(
                LocatedContent(path, StorageTier.REGISTERED, LookupStatus.VERIFIED_RECORD, item.content)
                for path in sorted(local_paths)
            ),
        )
        if change is None:
            raise OperationError(Diagnostic(
                ErrorCode.CONTENT_MISMATCH, "A measurable file with different bytes is required for repair.",
                logical_input_id=item_id,
            ))
        available = tuple(row for row in change.available if source is None or row.path == source)
        if not available:
            raise OperationError(Diagnostic(
                ErrorCode.CONTENT_MISSING, "Provide a separate file that matches the pin using --source.",
                logical_input_id=item_id,
            ))
        selected_path = available[0].path
        if not dry_run:
            workspace.restore_pinned(
                project.files, snapshot, item_id, selected_path, backup=backup, expected_modified=change.measured,
            )
        return snapshot, change, selected_path

    def diff(self, request: DiffRequest) -> ChangeSet:
        return self._diff.compare(request)

    def upstream(
        self,
        *,
        project: ProjectView | None = None,
        snapshot: Snapshot | None = None,
        scope: InputScope = _DEFAULT_SCOPE,
        policy: ExecutionPolicy = _DEFAULT_POLICY,
    ) -> UpstreamReport:
        intent = None
        if snapshot is None:
            project = project if project is not None else self.load_project()
            snapshot = self._snapshot(project)
            intent = project.intent
        return self._upstream.inspect(snapshot, intent=intent, scope=scope, policy=policy)

    def release(
        self, *, scope: InputScope = _DEFAULT_SCOPE, project: ProjectView | None = None, dry_run: bool = False,
    ) -> ReleasePlan | WorkspaceState:
        project = project if project is not None else self.load_project(recover=not dry_run)
        snapshot = self._snapshot(project)
        ids = tuple(sorted(select_input_ids(scope, snapshot)))
        planned = self.storage.workspace.plan_release(project.files, snapshot, ids)
        return planned if dry_run else self.storage.workspace.release(planned)

    @staticmethod
    def _snapshot(project: ProjectView) -> Snapshot:
        if project.snapshot is None:
            raise OperationError(Diagnostic(ErrorCode.INVALID_SNAPSHOT, "This operation requires a fixed Snapshot."))
        return project.snapshot


def _default_approval_root() -> Path:
    configured = Path(os.environ.get("XDG_STATE_HOME", ""))
    base = configured if configured.is_absolute() else Path.home() / ".local" / "state"
    return base / "mona" / "approvals"
