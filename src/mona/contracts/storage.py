"""Storage, transfer, and project mutation ports owned by Wave 2A."""

from __future__ import annotations

from collections.abc import Iterable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Protocol, runtime_checkable

from mona.contracts.common import (
    ExecutionPolicy,
    InputSet,
    ProjectFiles,
    ProjectRevision,
    WritePurpose,
    WriteScope,
)
from mona.contracts.diagnostics import Diagnostic
from mona.contracts.sources import DistributionEvidence, TransportLocation
from mona.core.canonical import ValidationError, integer
from mona.core.intent import Intent
from mona.core.models import Content, Source
from mona.core.pending import PendingResolution
from mona.core.snapshot import Snapshot
from mona.core.state import Availability, PlacementMethod, Verification, WorkspaceState


class StorageTier(StrEnum):
    WORKSPACE = "workspace"
    PRIVATE_CACHE = "private_cache"
    SHARED_POOL = "shared_pool"
    REGISTERED = "registered"
    STAGING = "staging"


class LookupStatus(StrEnum):
    VERIFIED_RECORD = "verified_record"
    NEEDS_VERIFICATION = "needs_verification"
    MISSING = "missing"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class LocatedContent:
    path: Path
    tier: StorageTier
    status: LookupStatus
    content: Content | None = None
    index_id: str | None = None

    # This allows use as a candidate for a read-only link. Materialization
    # still checks containment, ownership, and policy before use.
    trusted_readonly: bool = False


@dataclass(frozen=True, slots=True)
class FileVerification:
    expected: Content
    availability: Availability
    verification: Verification
    measured: Content | None = None
    diagnostics: tuple[Diagnostic, ...] = ()


@dataclass(frozen=True, slots=True)
class StoreQuery:
    """Lookup uses a fixed pin or matching evidence from current resolution."""

    key: str
    content: Content | None = None
    source: Source | None = None
    evidence: DistributionEvidence | None = None


@dataclass(frozen=True, slots=True)
class StoreLookup:
    key: str
    locations: tuple[LocatedContent, ...]
    diagnostics: tuple[Diagnostic, ...] = ()


@dataclass(frozen=True, slots=True)
class InventoryEntry:
    path: str
    content: Content


@dataclass(frozen=True, slots=True)
class FileInventory:
    inventory_id: str
    entries: tuple[InventoryEntry, ...]


@dataclass(frozen=True, slots=True)
class InventoryRequest:
    root: Path
    paths: tuple[str, ...] = ()


class Visibility(StrEnum):
    PROJECT_PRIVATE = "project_private"
    USER_PRIVATE = "user_private"
    SHARED = "shared"


@dataclass(frozen=True, slots=True)
class RegistrationRequest:
    root: Path
    inventory: FileInventory
    visibility: Visibility = Visibility.PROJECT_PRIVATE


@dataclass(frozen=True, slots=True)
class RediscoveryRequest:
    expected: tuple[Content, ...]
    roots: tuple[Path, ...] = ()
    files: tuple[Path, ...] = ()


@runtime_checkable
class Storage(Protocol):
    """Unified store read port, with explicit registration and discovery."""

    def find(self, queries: tuple[StoreQuery, ...], *, policy: ExecutionPolicy) -> tuple[StoreLookup, ...]:
        """Read indices and file metadata without full-file hashing or tree walks."""
        ...

    def verify(self, location: LocatedContent, *, expected: Content) -> FileVerification: ...

    def evidence_from_pin(self, request: TransferRequest, *, content: Content) -> bool | None:
        """Use a trusted pin to reject or satisfy evidence. None requires file bytes."""
        ...

    def verify_evidence(
        self, path: Path, requests: tuple[TransferRequest, ...], *, expected: Content,
    ) -> tuple[bool, ...]:
        """Verify each request against the same measured file and expected Content."""
        ...

    def inventory(self, request: InventoryRequest) -> FileInventory: ...

    def register(self, request: RegistrationRequest) -> tuple[LocatedContent, ...]: ...

    def rediscover(
        self, request: RediscoveryRequest, *, policy: ExecutionPolicy
    ) -> tuple[LocatedContent, ...]: ...


@dataclass(frozen=True, slots=True)
class CacheStats:
    entries: int
    logical_bytes: int
    physical_bytes: int | None


@dataclass(frozen=True, slots=True)
class CacheRemoval:
    content: Content
    safe: bool
    diagnostics: tuple[Diagnostic, ...] = ()


@dataclass(frozen=True, slots=True)
class CacheRemovalPlan:
    items: tuple[CacheRemoval, ...]
    total_reclaimable_bytes: int | None


@runtime_checkable
class CacheWriter(Protocol):
    """A privately staged cache entry, with final SHA-256/size verification."""

    @property
    def staging_path(self) -> Path: ...

    @property
    def existing(self) -> LocatedContent | None:
        """An already verified entry that became available under the lock."""
        ...

    def commit(self, content: Content) -> LocatedContent: ...


@runtime_checkable
class Cache(Protocol):
    """Personal content-addressed storage and index lifecycle operations."""

    def find(self, queries: tuple[StoreQuery, ...]) -> tuple[StoreLookup, ...]: ...

    def writer(self, query: StoreQuery) -> AbstractContextManager[CacheWriter]:
        """Serialize applicable writes and isolate uncommitted staging files."""
        ...

    def usage(self) -> CacheStats: ...

    def verify(self, contents: tuple[Content, ...]) -> tuple[FileVerification, ...]: ...

    def rebuild_index(self) -> CacheStats: ...

    def plan_removal(self, contents: tuple[Content, ...]) -> CacheRemovalPlan: ...

    def remove(self, plan: CacheRemovalPlan) -> CacheStats:
        """Revalidate recoverability and active references before any deletion."""
        ...


@dataclass(frozen=True, slots=True)
class SharedPoolSpec:
    pool_id: str
    root: Path
    index_path: Path
    trusted_readonly: bool = False


@dataclass(frozen=True, slots=True)
class PoolUpdate:
    pool: SharedPoolSpec
    add: tuple[LocatedContent, ...] = ()
    remove: tuple[Content, ...] = ()


@dataclass(frozen=True, slots=True)
class PoolUpdatePlan:
    update: PoolUpdate
    expected_index_id: str | None
    diagnostics: tuple[Diagnostic, ...] = ()


@runtime_checkable
class SharedPool(Protocol):
    """Reader of one static index, with zero required write permissions."""

    @property
    def spec(self) -> SharedPoolSpec: ...

    def find(self, queries: tuple[StoreQuery, ...]) -> tuple[StoreLookup, ...]: ...

    def verify(self, contents: tuple[Content, ...]) -> tuple[FileVerification, ...]: ...


@runtime_checkable
class SharedPoolAdmin(Protocol):
    """Explicit administrator operations separated from ordinary pool reads."""

    def plan_update(self, update: PoolUpdate) -> PoolUpdatePlan: ...

    def apply_update(self, plan: PoolUpdatePlan) -> str: ...

    def rebuild_index(self, pool: SharedPoolSpec) -> str: ...


class PlacementMode(StrEnum):
    NORMAL = "normal"
    STRICT = "strict"


class PlacementAction(StrEnum):
    KEEP = "keep"
    INSTALL = "install"
    REPAIR = "repair"
    SKIP_RELEASED = "skip_released"
    CONFLICT = "conflict"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class MaterializationRequest:
    """A preselected InputSet used for the file list, Snapshot, and placement."""

    inputs: InputSet
    target: Path
    snapshot_id: str | None = None
    mode: PlacementMode = PlacementMode.NORMAL
    requested_method: PlacementMethod | None = None
    restore_released: bool = False
    project: ProjectFiles | None = None

    @property
    def write_scope(self) -> WriteScope:
        scope = WriteScope(self.target, tuple(item.path for item in self.inputs.inputs))
        if self.project is not None:
            self.project.validate_write_scopes((scope,))
        return scope


@dataclass(frozen=True, slots=True)
class Placement:
    logical_input_id: str
    path: str
    action: PlacementAction
    method: PlacementMethod | None
    content: Content | None
    location: LocatedContent | None = None
    additional_bytes: int | None = None
    diagnostics: tuple[Diagnostic, ...] = ()
    release_cleared: bool = False


@dataclass(frozen=True, slots=True)
class MaterializationPlan:
    request: MaterializationRequest
    placements: tuple[Placement, ...]
    diagnostics: tuple[Diagnostic, ...] = ()


@dataclass(frozen=True, slots=True)
class MaterializationResult:
    placements: tuple[Placement, ...]
    complete: bool
    diagnostics: tuple[Diagnostic, ...] = ()


@dataclass(frozen=True, slots=True)
class PlacementConstraints:
    """Execution limits derived from the approved or internally accepted plan."""

    write_scopes: tuple[WriteScope, ...]
    max_additional_storage_bytes: int | None = None
    max_temporary_bytes: int | None = None

    def __post_init__(self) -> None:
        for limit in (self.max_additional_storage_bytes, self.max_temporary_bytes):
            if limit is not None:
                integer(limit)

    def permits(self, destination: Path) -> bool:
        return any(
            scope.purpose is WritePurpose.MATERIALIZATION and scope.permits(destination)
            for scope in self.write_scopes
        )


@runtime_checkable
class Materializer(Protocol):
    """Shared implementation for normal and strict materialization.

    The planner uses inexpensive metadata. The executor validates targets,
    verifies Content, and checks write scope and ownership before placement.
    Treat hardlink and symlink only as policy options under explicit trust.
    Refuse fallback before writing if it might exceed the supplied capacity
    ceilings or change the permitted destinations.
    """

    def plan(
        self, request: MaterializationRequest, *, policy: ExecutionPolicy
    ) -> MaterializationPlan: ...

    def materialize(
        self, plan: MaterializationPlan, *, policy: ExecutionPolicy, constraints: PlacementConstraints
    ) -> MaterializationResult: ...


@runtime_checkable
class TransferReservation(Protocol):
    """A concurrency-safe body-byte reservation for a transfer attempt."""

    @property
    def remaining_bytes(self) -> int | None: ...

    def consume(self, received: int) -> None:
        """Debit every received body chunk, including failed attempts."""
        ...


@runtime_checkable
class TransferBudget(Protocol):
    """A single budget for all members and attempts in an operation."""

    @property
    def consumed_bytes(self) -> int: ...

    def reserve(self, size: int | None) -> AbstractContextManager[TransferReservation]:
        """Atomically reserve bytes and release unused bytes when the attempt ends."""
        ...


@dataclass(frozen=True, slots=True)
class TransferRequest:
    key: str
    source: Source
    locations: tuple[TransportLocation, ...]
    staging_path: Path
    expected: Content | None = None
    evidence: DistributionEvidence = field(default_factory=DistributionEvidence)
    public_only: bool = False


class TransferStatus(StrEnum):
    COMPLETE = "complete"
    INTERRUPTED = "interrupted"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class TransferResult:
    key: str
    source: Source
    status: TransferStatus
    received_bytes: int
    content: Content | None = None
    diagnostics: tuple[Diagnostic, ...] = ()

    def __post_init__(self) -> None:
        integer(self.received_bytes)
        if (self.status is TransferStatus.COMPLETE) != (self.content is not None):
            raise ValidationError("Only a complete transfer can return a Content pin")


@runtime_checkable
class Transfer(Protocol):
    """Stream to private staging, hashing in one pass and enforcing policy.

    Move bytes to a completed store only after a complete verification.
    Use one operation budget across the batch and all retries.
    """

    def acquire(
        self,
        requests: Iterable[TransferRequest],
        *,
        policy: ExecutionPolicy,
        budget: TransferBudget,
    ) -> tuple[TransferResult, ...]: ...


@dataclass(frozen=True, slots=True)
class ReleasePlan:
    files: ProjectFiles
    snapshot_id: str
    logical_input_ids: tuple[str, ...]
    releasable: tuple[str, ...]
    diagnostics: tuple[Diagnostic, ...] = ()


@runtime_checkable
class Workspace(Protocol):
    def inspect(
        self,
        files: ProjectFiles,
        snapshot: Snapshot,
        *,
        logical_input_ids: tuple[str, ...] | None = None,
        verify: bool = False,
    ) -> WorkspaceState: ...

    def rebuild(self, files: ProjectFiles, snapshot: Snapshot) -> WorkspaceState:
        """Rebuild without restoring ownership assertions or changing real data."""
        ...

    def plan_release(
        self, files: ProjectFiles, snapshot: Snapshot, logical_input_ids: tuple[str, ...]
    ) -> ReleasePlan: ...

    def release(self, plan: ReleasePlan) -> WorkspaceState:
        """Prevalidate the whole batch, references, and ownership under lock."""
        ...


@dataclass(frozen=True, slots=True)
class ProjectMutation:
    """New file states staged together. None preserves the existing file."""

    intent: Intent | None = None
    snapshot: Snapshot | None = None
    pending: PendingResolution | None = None
    clear_pending: bool = False

    def __post_init__(self) -> None:
        if self.pending is not None and self.clear_pending:
            raise ValidationError("A transaction cannot both replace and clear Pending")


@dataclass(frozen=True, slots=True)
class RecoveryReport:
    revision: ProjectRevision
    recovered: bool
    diagnostics: tuple[Diagnostic, ...] = ()


@runtime_checkable
class ProjectWriteSession(Protocol):
    @property
    def revision(self) -> ProjectRevision: ...

    def stage(self, mutation: ProjectMutation) -> None: ...

    def commit(self) -> ProjectRevision: ...


@runtime_checkable
class ProjectTransaction(Protocol):
    """Serialize writers, check original bytes, and recover interrupted commits."""

    def revision(self, files: ProjectFiles) -> ProjectRevision: ...

    def begin(
        self, files: ProjectFiles, *, expected: ProjectRevision,
        write_scopes: tuple[WriteScope, ...] = (),
    ) -> AbstractContextManager[ProjectWriteSession]:
        """Lock and verify the expected revision before staging writes.

        Revalidate file targets and reject overlap between project metadata
        (including custom Snapshot names) and any materialization path.
        """
        ...

    def recover(self, files: ProjectFiles) -> RecoveryReport: ...
