"""Diff, planning, synchronization, sharing, and publication ports for Wave 2C."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Protocol, runtime_checkable

from mona.contracts.common import (
    Completeness,
    ExecutionPolicy,
    InputScope,
    InputSet,
    ProjectFiles,
    ProjectRevision,
    WriteScope,
)
from mona.contracts.diagnostics import Diagnostic
from mona.contracts.sources import DistributionSet, UpstreamObservation
from mona.contracts.storage import (
    FileVerification,
    LocatedContent,
    MaterializationPlan,
    MaterializationResult,
    StoreLookup,
)
from mona.core.binding import Binding
from mona.core.canonical import (
    JSONValue,
    ValidationError,
    canonicalize,
    digest,
    integer,
    placement_path,
)
from mona.core.intent import Intent
from mona.core.models import INPUT_ROLES, Content, Selection, Source
from mona.core.pending import PendingResolution
from mona.core.snapshot import ImportRecord, RequestResolution, Snapshot
from mona.core.state import WorkspaceState


@dataclass(frozen=True, slots=True)
class ProjectView:
    """One consistent view of the project files and separate Workspace state."""

    files: ProjectFiles
    revision: ProjectRevision
    intent: Intent | None = None
    snapshot: Snapshot | None = None
    pending: PendingResolution | None = None
    workspace: WorkspaceState | None = None


class Comparison(StrEnum):
    INTENT_SNAPSHOT = "intent_snapshot"
    SNAPSHOT_WORKSPACE = "snapshot_workspace"
    SNAPSHOT_UPSTREAM = "snapshot_upstream"
    SNAPSHOT_SNAPSHOT = "snapshot_snapshot"
    WORKSPACE_STORAGE = "workspace_storage"
    COMMITTED_DEFINITION = "committed_definition"
    COMMITTED_WORKSPACE = "committed_workspace"


class ChangeKind(StrEnum):
    REQUEST_ADDED = "request_added"
    REQUEST_REMOVED = "request_removed"
    REQUEST_CHANGED = "request_changed"
    MEMBERSHIP_CHANGED = "membership_changed"
    SOURCE_CHANGED = "source_changed"
    CONTENT_CHANGED = "content_changed"
    PLACEMENT_CHANGED = "placement_changed"
    SELECTION_CHANGED = "selection_changed"
    BINDING_CHANGED = "binding_changed"
    DOWNLOAD = "download"
    REUSE = "reuse"
    NOT_MATERIALIZED = "not_materialized"
    RELEASED = "released"
    WORKSPACE_MISMATCH = "workspace_mismatch"
    UPSTREAM_CHANGED = "upstream_changed"
    UNPINNED = "unpinned"
    CONFLICT = "conflict"
    UNRESOLVABLE = "unresolvable"
    DEFINITION_CHANGED = "definition_changed"
    PLACEMENT_INSTALLED = "placement_installed"
    PLACEMENT_RESTORED = "placement_restored"


@dataclass(frozen=True, slots=True)
class FieldValue:
    """Represent present null independently of missing and unknown values."""

    known: bool
    present: bool
    value: JSONValue = None

    def __post_init__(self) -> None:
        if not self.known and self.present:
            raise ValidationError("An unknown value cannot be present")
        if not self.present and self.value is not None:
            raise ValidationError("A missing value cannot contain data")


@dataclass(frozen=True, slots=True)
class Change:
    kind: ChangeKind
    field: str
    before: FieldValue
    after: FieldValue
    logical_input_id: str | None = None
    request_key: str | None = None
    diagnostics: tuple[Diagnostic, ...] = ()


@dataclass(frozen=True, slots=True)
class ChangeSet:
    comparison: Comparison
    changes: tuple[Change, ...]
    diagnostics: tuple[Diagnostic, ...] = ()


@dataclass(frozen=True, slots=True)
class DiffRequest:
    comparison: Comparison
    scope: InputScope = field(default_factory=InputScope)
    intent: Intent | None = None
    snapshot: Snapshot | None = None
    other_snapshot: Snapshot | None = None
    workspace: WorkspaceState | None = None
    upstream: tuple[UpstreamObservation, ...] = ()
    reuse: tuple[StoreLookup, ...] = ()


@runtime_checkable
class DiffEngine(Protocol):
    """Compare the states supplied by the caller without external I/O."""

    def compare(self, request: DiffRequest) -> ChangeSet: ...


class PlanOperation(StrEnum):
    SYNC = "sync"
    RESOLVE = "resolve"
    STATUS = "status"
    RESTORE = "restore"
    VERIFY = "verify"
    UPDATE = "update"
    MATERIALIZE = "materialize"
    PUBLIC_VERIFY = "public_verify"


class ContentTransition(StrEnum):
    RETAIN = "retain"
    PIN = "pin"
    REBIND = "rebind"
    REVISE = "revise"
    EXCLUDE = "exclude"


@dataclass(frozen=True, slots=True)
class PlannedInput:
    logical_input_id: str
    request_key: str
    sources: tuple[Source, ...]
    path: str
    transition: ContentTransition
    before: Content | None = None
    expected: Content | None = None
    role: str = "file"

    def __post_init__(self) -> None:
        placement_path(self.path)
        if self.role not in INPUT_ROLES:
            raise ValidationError("Unknown logical input role in plan")


@dataclass(frozen=True, slots=True)
class PlanSemantics:
    """The approved operation independently of cache and transfer estimates."""

    operation: PlanOperation
    scope: InputScope
    intent_fingerprint: str | None
    base_snapshot_id: str | None
    pending_id: str | None
    inputs: tuple[PlannedInput, ...]
    pending_record_id: str | None = None
    bindings: tuple[Binding, ...] = ()
    write_scopes: tuple[WriteScope, ...] = ()
    selections: tuple[Selection, ...] = ()
    requests: tuple[RequestResolution, ...] = ()
    target: Path | None = None

    def __post_init__(self) -> None:
        if (self.pending_id is None) != (self.pending_record_id is None):
            raise ValidationError("Pending set and progress identifiers must be supplied together")
        ids = {item.logical_input_id for item in self.inputs}
        if len(ids) != len(self.inputs):
            raise ValidationError("Duplicate logical input in plan")
        if len({request.key for request in self.requests}) != len(self.requests):
            raise ValidationError("Duplicate request in plan")
        if self.target is not None and (
            not isinstance(self.target, Path) or not self.target.is_absolute() or ".." in self.target.parts
        ):
            raise ValidationError("Plan target must be an absolute normalized path")

    def to_dict(self) -> dict[str, JSONValue]:
        def selectors(kind: str) -> list[list[str]]:
            return [[selector.kind.value, selector.value] for selector in getattr(self.scope, kind)]

        def content_parts(content: Content | None) -> dict[str, str | int] | None:
            return None if content is None else content.to_dict()

        return {
            "operation": self.operation.value,
            "scope": {
                "all_inputs": self.scope.all_inputs,
                "include": selectors("include"),
                "exclude": selectors("exclude"),
            },
            "intent_fingerprint": self.intent_fingerprint,
            "base_snapshot_id": self.base_snapshot_id,
            "pending_id": self.pending_id,
            "pending_record_id": self.pending_record_id,
            "target": str(self.target) if self.target is not None else None,
            "requests": [record.to_dict() for record in sorted(self.requests, key=lambda r: r.key)],
            "inputs": [
                {
                    "id": item.logical_input_id,
                    "request": item.request_key,
                    "sources": sorted(
                        (source.to_dict() for source in item.sources),
                        key=canonicalize,
                    ),
                    "path": item.path,
                    "transition": item.transition.value,
                    "role": item.role,
                    "before": content_parts(item.before),
                    "expected": content_parts(item.expected),
                }
                for item in sorted(self.inputs, key=lambda item: item.logical_input_id)
            ],
            "bindings": [binding.to_dict() for binding in sorted(self.bindings, key=lambda value: value.id)],
            "selections": [
                selection.to_dict() for selection in sorted(self.selections, key=lambda value: value.name)
            ],
            "write_scopes": [
                [str(scope.root), list(scope.paths), scope.recursive, scope.purpose.value]
                for scope in sorted(self.write_scopes, key=lambda scope: (
                    str(scope.root), scope.paths, scope.recursive, scope.purpose.value
                ))
            ],
        }

    @property
    def id(self) -> str:
        return digest("plan", self.to_dict())


@dataclass(frozen=True, slots=True)
class PlanTotals:
    logical_inputs: int = 0
    unique_contents: int = 0
    total_logical_bytes: int | None = None
    total_unique_bytes: int | None = None
    materialized_bytes: int | None = None
    reusable_bytes: int | None = None
    conditional_reuse_bytes: int | None = None
    new_download_contents: int | None = None
    new_download_bytes: int | None = None
    additional_storage_bytes: int | None = None
    temporary_bytes: int | None = None
    unknown_size_inputs: int = 0
    unresolved_changes: int = 0
    blockers: int = 0

    def __post_init__(self) -> None:
        for name in self.__dataclass_fields__:
            quantity = getattr(self, name)
            if quantity is not None:
                integer(quantity)


@dataclass(frozen=True, slots=True)
class PlanRequest:
    operation: PlanOperation
    policy: ExecutionPolicy = field(default_factory=ExecutionPolicy)
    scope: InputScope = field(default_factory=InputScope)
    project: ProjectView | None = None
    snapshot: Snapshot | None = None
    target: Path | None = None

    def __post_init__(self) -> None:
        if self.snapshot is not None and self.project is not None:
            raise ValidationError("Select an explicit Snapshot or a project")
        if self.target is not None and (
            not isinstance(self.target, Path) or not self.target.is_absolute() or ".." in self.target.parts
        ):
            raise ValidationError("Plan target must be an absolute normalized path")


@dataclass(frozen=True, slots=True)
class ResolvedInputs:
    concrete: InputSet
    requests: tuple[RequestResolution, ...]
    resolutions: tuple[DistributionSet, ...] = ()


@dataclass(frozen=True, slots=True)
class Plan:
    request: PlanRequest
    semantics: PlanSemantics
    resolved: ResolvedInputs
    totals: PlanTotals
    completeness: Completeness = field(default_factory=Completeness)
    changes: tuple[ChangeSet, ...] = ()
    materialization: MaterializationPlan | None = None
    diagnostics: tuple[Diagnostic, ...] = ()

    def __post_init__(self) -> None:
        sem = self.semantics
        if (sem.operation, sem.scope, sem.target) != (self.request.operation, self.request.scope, self.request.target):
            raise ValidationError("Plan semantics differ from the operation request")
        if set(sem.requests) != set(self.resolved.requests):
            raise ValidationError("Plan semantics omit or change resolved request mappings")
        if set(sem.bindings) != set(self.resolved.concrete.bindings):
            raise ValidationError("Plan semantics omit or change resolved Bindings")
        if set(sem.selections) != set(self.resolved.concrete.selections):
            raise ValidationError("Plan semantics omit or change resolved Selections")
        planned = {
            item.logical_input_id: item for item in sem.inputs
            if item.transition is not ContentTransition.EXCLUDE
        }
        if planned.keys() != {item.id for item in self.resolved.concrete.inputs}:
            raise ValidationError("Plan semantics differ from the concrete input set")
        for item in self.resolved.concrete.inputs:
            entry = planned[item.id]
            if (
                entry.path, frozenset(entry.sources), entry.role, entry.expected
            ) != (item.path, frozenset(item.sources), item.role, item.content):
                raise ValidationError("Plan semantics omit or change a concrete input")
        if self.request.project is not None:
            self.request.project.files.validate_write_scopes(sem.write_scopes)


@runtime_checkable
class Planner(Protocol):
    """Read-only planning. Does not acquire, write, or record adoption."""

    def plan(self, request: PlanRequest) -> Plan: ...


@dataclass(frozen=True, slots=True)
class ApprovalLimits:
    max_download_bytes: int
    max_additional_storage_bytes: int | None = None
    max_temporary_bytes: int | None = None

    def __post_init__(self) -> None:
        integer(self.max_download_bytes)
        for value in (self.max_additional_storage_bytes, self.max_temporary_bytes):
            if value is not None:
                integer(value)


@dataclass(frozen=True, slots=True)
class ApprovedPlan:
    semantics_id: str
    limits: ApprovalLimits


@dataclass(frozen=True, slots=True)
class ApprovalResult:
    allowed: bool
    diagnostics: tuple[Diagnostic, ...] = ()


@runtime_checkable
class Approval(Protocol):
    """Bind approval to operation semantics and resource ceilings."""

    def issue(self, plan: Plan, *, limits: ApprovalLimits) -> ApprovedPlan: ...

    def validate(self, approval: ApprovedPlan, *, current: Plan) -> ApprovalResult:
        """Accept within-ceiling cost improvements with unchanged semantics."""
        ...


@dataclass(frozen=True, slots=True)
class WorkspaceVerification:
    logical_input_id: str
    path: str
    result: FileVerification
    available: tuple[LocatedContent, ...] = ()


@dataclass(frozen=True, slots=True)
class SyncResult:
    """Execution evidence. Changes describe committed effects; assessment_changes are preflight comparisons."""

    completeness: Completeness
    project: ProjectView | None = None
    materialization: MaterializationResult | None = None
    received_bytes: int = 0
    changes: tuple[ChangeSet, ...] = ()
    diagnostics: tuple[Diagnostic, ...] = ()
    verifications: tuple[WorkspaceVerification, ...] = ()
    assessment_changes: tuple[ChangeSet, ...] = ()
    unplaced_inputs: int | None = None


@runtime_checkable
class Sync(Protocol):
    def execute(self, plan: Plan, *, approval: ApprovedPlan | None = None) -> SyncResult:
        """Revalidate through the same planner and honor approved semantics."""
        ...


@dataclass(frozen=True, slots=True)
class ContentPin:
    logical_input_id: str
    content: Content


@runtime_checkable
class PendingController(Protocol):
    """Manage the shared Pending checkpoint through the transaction port."""

    def validate(self, project: ProjectView) -> PendingResolution | None: ...

    def adopt(self, project: ProjectView, pending: PendingResolution) -> ProjectView: ...

    def pin(self, project: ProjectView, pins: tuple[ContentPin, ...]) -> ProjectView: ...

    def partial_snapshot(self, project: ProjectView, scope: InputScope) -> Snapshot: ...

    def promote(self, project: ProjectView) -> ProjectView: ...


class SnapshotOrigin(StrEnum):
    LOCAL = "local"
    GIT = "git"


@dataclass(frozen=True, slots=True)
class SnapshotReference:
    origin: SnapshotOrigin
    path: str
    repository: str | None = None
    revision: str | None = None
    expected_id: str | None = None


@dataclass(frozen=True, slots=True)
class ImportedDefinition:
    reference: SnapshotReference
    snapshot: Snapshot
    resolved_commit: str | None = None


@dataclass(frozen=True, slots=True)
class ImportRequest:
    source: SnapshotReference
    target: ProjectView
    scope: InputScope = field(default_factory=InputScope)
    placement_prefix: str | None = None


@dataclass(frozen=True, slots=True)
class ImportPlan:
    request: ImportRequest
    source: ImportedDefinition
    definition: Snapshot | None
    changes: tuple[Change, ...]
    diagnostics: tuple[Diagnostic, ...] = ()


@runtime_checkable
class SnapshotImporter(Protocol):
    """Load untrusted definitions as data and import explicit selections by value."""

    def load(self, reference: SnapshotReference, *, policy: ExecutionPolicy) -> ImportedDefinition: ...

    def plan(self, request: ImportRequest, *, policy: ExecutionPolicy) -> ImportPlan: ...

    def apply(self, plan: ImportPlan) -> ProjectView: ...


class ThreeWayDisposition(StrEnum):
    UNCHANGED = "unchanged"
    UPSTREAM_ONLY = "upstream_only"
    LOCAL_ONLY = "local_only"
    BOTH_SAME = "both_same"
    CONFLICT = "conflict"
    UPSTREAM_DELETED = "upstream_deleted"
    LOCAL_EXCLUDED = "local_excluded"
    BASE_MISSING = "base_missing"


@dataclass(frozen=True, slots=True)
class ThreeWayChange:
    source_input_id: str
    target_input_id: str
    field: str
    disposition: ThreeWayDisposition
    base_fingerprint: str | None
    local: FieldValue
    upstream: FieldValue


@dataclass(frozen=True, slots=True)
class ThreeWayReport:
    base_snapshot_id: str | None
    upstream_snapshot_id: str
    local_snapshot_id: str
    changes: tuple[ThreeWayChange, ...]
    diagnostics: tuple[Diagnostic, ...] = ()


@runtime_checkable
class ThreeWayDiff(Protocol):
    def compare(
        self, base: ImportRecord | None, local: Snapshot, upstream: Snapshot
    ) -> ThreeWayReport:
        """Report field changes and missing bases without adopting changes."""
        ...


@dataclass(frozen=True, slots=True)
class SourceRebinding:
    logical_input_id: str
    sources: tuple[Source, ...]


@dataclass(frozen=True, slots=True)
class PublicationRequest:
    snapshot: Snapshot
    rebindings: tuple[SourceRebinding, ...]
    scope: InputScope = field(default_factory=InputScope)
    redact_metadata_fields: tuple[str, ...] = ()


class SourceRestorationStatus(StrEnum):
    VERIFIED = "verified"
    NOT_CHECKED = "not_checked"
    UNAVAILABLE = "unavailable"
    MISMATCH = "mismatch"
    LOCAL_ONLY = "local_only"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class SourceRestoration:
    logical_input_id: str
    source: Source
    expected: Content
    status: SourceRestorationStatus
    received_bytes: int = 0
    observed: Content | None = None
    diagnostics: tuple[Diagnostic, ...] = ()


@dataclass(frozen=True, slots=True)
class PublicationPlan:
    request: PublicationRequest
    expected_download_bytes: int | None
    changes: tuple[Change, ...]
    diagnostics: tuple[Diagnostic, ...] = ()


@dataclass(frozen=True, slots=True)
class PublicationResult:
    snapshot: Snapshot | None
    sources: tuple[SourceRestoration, ...]
    diagnostics: tuple[Diagnostic, ...] = ()


@runtime_checkable
class Publisher(Protocol):
    """Verify source rebindings and emit an explicitly reviewed definition."""

    def plan(self, request: PublicationRequest, *, policy: ExecutionPolicy) -> PublicationPlan: ...

    def publish(self, plan: PublicationPlan, *, policy: ExecutionPolicy) -> PublicationResult: ...


@dataclass(frozen=True, slots=True)
class PublicVerificationRequest:
    snapshot: Snapshot
    scope: InputScope = field(default_factory=InputScope)
    max_download_bytes: int | None = None

    def __post_init__(self) -> None:
        if self.max_download_bytes is not None:
            integer(self.max_download_bytes)


@dataclass(frozen=True, slots=True)
class PublicVerificationPlan:
    request: PublicVerificationRequest
    targets: tuple[SourceRestoration, ...]
    expected_download_bytes: int | None
    diagnostics: tuple[Diagnostic, ...] = ()


@dataclass(frozen=True, slots=True)
class ContentRestoration:
    content: Content
    publicly_restored: bool | None
    logical_input_ids: tuple[str, ...]
    diagnostics: tuple[Diagnostic, ...] = ()


@dataclass(frozen=True, slots=True)
class PublicVerificationReport:
    snapshot_id: str
    dataset_id: str
    checked_at: str
    product_version: str
    scope: InputScope
    sources: tuple[SourceRestoration, ...]
    contents: tuple[ContentRestoration, ...]
    publicly_restored: bool | None
    received_bytes: int
    diagnostics: tuple[Diagnostic, ...] = ()


@runtime_checkable
class PublicVerifier(Protocol):
    """Use anonymous published locations and isolated staging for verification."""

    def plan(self, request: PublicVerificationRequest) -> PublicVerificationPlan: ...

    def verify(self, plan: PublicVerificationPlan) -> PublicVerificationReport: ...
