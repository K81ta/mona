"""Provider and adoption contracts."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Protocol, runtime_checkable

from mona.contracts.common import ExecutionPolicy
from mona.contracts.diagnostics import Diagnostic
from mona.core.canonical import ValidationError, integer, text
from mona.core.intent import Request
from mona.core.models import CHECKSUM_LENGTHS, BsdChecksum, Content, Source
from mona.core.snapshot import Snapshot


class EvidenceBasis(StrEnum):
    USER_EXPECTATION = "user_expectation"
    CURRENT_UPSTREAM = "current_upstream"
    HISTORICAL_RECORD = "historical_record"
    MEASURED_BYTES = "measured_bytes"


@dataclass(frozen=True, slots=True)
class ChecksumEvidence:
    algorithm: str
    checksum: str
    basis: EvidenceBasis

    def __post_init__(self) -> None:
        width = CHECKSUM_LENGTHS.get(text(self.algorithm))
        if (
            width is None
            or not isinstance(self.checksum, str)
            or len(self.checksum) != width
            or any(c not in "0123456789abcdef" for c in self.checksum)
        ):
            raise ValidationError("Invalid checksum evidence")
        if not isinstance(self.basis, EvidenceBasis):
            raise ValidationError("Invalid checksum evidence basis")


@dataclass(frozen=True, slots=True)
class DistributionEvidence:
    """Observations about a concrete distribution.

    Checksum and size evidence can authorize verification or candidate lookup.
    Content pinning requires measured bytes or an already fixed Content pin.
    Historical evidence alone cannot identify current content at a mutable URL.
    Stability describes distribution versioning rather than byte verification.
    """

    size: int | None = None
    checksums: tuple[ChecksumEvidence, ...] = ()
    immutable_version: bool = False
    current_version_confirmed: bool = False
    bsd_checksum: BsdChecksum | None = None

    def __post_init__(self) -> None:
        if self.size is not None:
            integer(self.size)
        if self.bsd_checksum is not None and (
            not isinstance(self.bsd_checksum, BsdChecksum)
            or (self.size is not None and not self.bsd_checksum.matches_size(self.size))
        ):
            raise ValidationError("Invalid distribution BSD checksum or block count")


class ReadRole(StrEnum):
    R1 = "R1"
    R2 = "R2"
    SINGLE = "single"
    READ = "read"
    UNPAIRED = "unpaired"
    TECHNICAL = "technical"
    UNKNOWN = "unknown"


class RelationBasis(StrEnum):
    ARCHIVE_METADATA = "archive_metadata"
    FILENAME_INFERENCE = "filename_inference"
    USER_DECLARATION = "user_declaration"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class ReadRelation:
    geo_series: str | None = None
    geo_sample: str | None = None
    archive_sample: str | None = None
    experiment: str | None = None
    run: str | None = None
    role: ReadRole = ReadRole.UNKNOWN
    pair_key: str | None = None
    basis: RelationBasis = RelationBasis.UNKNOWN


@dataclass(frozen=True, slots=True)
class Distribution:
    """A concrete resolved member, with proposed placement and archive facts."""

    source: Source
    evidence: DistributionEvidence = DistributionEvidence()
    suggested_path: str | None = None
    occurrence_key: str | None = None
    reads: ReadRelation | None = None


@dataclass(frozen=True, slots=True)
class SearchQuery:
    query: str
    distribution: str | None = None
    cursor: str | None = None
    limit: int = 50

    def __post_init__(self) -> None:
        text(self.query)
        if integer(self.limit) < 1:
            raise ValidationError("Search limit must be positive")


@dataclass(frozen=True, slots=True)
class SearchHit:
    provider: str
    accession: str
    description: str | None = None


@dataclass(frozen=True, slots=True)
class SearchResult:
    hits: tuple[SearchHit, ...]
    next_cursor: str | None = None
    diagnostics: tuple[Diagnostic, ...] = ()


class ResolutionStatus(StrEnum):
    COMPLETE = "complete"
    PARTIAL = "partial"
    UNAVAILABLE = "unavailable"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class DistributionSet:
    request_key: str
    status: ResolutionStatus
    distributions: tuple[Distribution, ...]
    diagnostics: tuple[Diagnostic, ...] = ()


class UpstreamStatus(StrEnum):
    AVAILABLE = "available"
    LOCATOR_CHANGED = "locator_changed"
    METADATA_CHANGED = "metadata_changed"
    RELEASE_ADDED = "release_added"
    DISTRIBUTION_REMOVED = "distribution_removed"
    CHECKSUM_CHANGED = "checksum_changed"
    SIZE_CHANGED = "size_changed"
    CONTENT_CHANGED = "content_changed"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class UpstreamObservation:
    source: Source
    status: UpstreamStatus
    current: Distribution | None = None
    diagnostics: tuple[Diagnostic, ...] = ()


@dataclass(frozen=True, slots=True)
class TransportLocation:
    """A locator that lives only in memory for a single transfer operation.

    The locator may be short-lived. Its URL and representation validator must
    never be serialized to shared files or included in diagnostics. Connection
    policy and redirect validation also apply inside the transfer port.
    """

    url: str = field(repr=False)
    representation_validator: str | None = field(default=None, repr=False)
    anonymous: bool = True


@runtime_checkable
class Provider(Protocol):
    """Metadata operations. An offline policy forbids external DNS and I/O."""

    @property
    def name(self) -> str: ...

    def search(self, query: SearchQuery, *, policy: ExecutionPolicy) -> SearchResult: ...

    def resolve(self, request: Request, *, policy: ExecutionPolicy) -> DistributionSet: ...

    def inspect(
        self, sources: tuple[Source, ...], *, policy: ExecutionPolicy
    ) -> tuple[UpstreamObservation, ...]: ...

    def locate(
        self, source: Source, *, policy: ExecutionPolicy, public_only: bool = False
    ) -> tuple[TransportLocation, ...]: ...


@runtime_checkable
class ProviderRegistry(Protocol):
    def names(self) -> tuple[str, ...]: ...

    def get(self, provider: str) -> Provider:
        """Return the matching implementation or raise UNSUPPORTED_PROVIDER.

        Complete portable Source coordinates may name a provider unavailable
        in this installation. The loader preserves the definition. Restoration
        must report the missing implementation explicitly and retain the pin.
        """
        ...


class AdoptionFormat(StrEnum):
    FILES = "files"
    DELIMITED = "delimited"
    CHECKSUM_LIST = "checksum_list"
    FETCHNGS_1 = "fetchngs_1"
    FETCHNGS_2 = "fetchngs_2"


class AdoptionRelation(StrEnum):
    DISTRIBUTION_MATCH = "distribution_match"
    RENAMED = "renamed"
    CONVERTED = "converted"
    MERGED = "merged"
    RECOMPRESSED = "recompressed"
    INSUFFICIENT_METADATA = "insufficient_metadata"
    UNDETERMINED = "undetermined"


@dataclass(frozen=True, slots=True)
class AdoptionInput:
    root: Path
    files: tuple[Path, ...] = ()
    metadata_files: tuple[Path, ...] = ()
    format: AdoptionFormat | None = None
    column_mapping: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class AdapterProbe:
    formats: tuple[AdoptionFormat, ...]
    diagnostics: tuple[Diagnostic, ...] = ()


@dataclass(frozen=True, slots=True)
class AdoptionEntry:
    path: str
    relation: AdoptionRelation
    possible_sources: tuple[Source, ...] = ()
    declared_checksums: tuple[ChecksumEvidence, ...] = ()
    reads: ReadRelation | None = None
    diagnostics: tuple[Diagnostic, ...] = ()


@dataclass(frozen=True, slots=True)
class AdoptionBatch:
    entries: tuple[AdoptionEntry, ...]
    diagnostics: tuple[Diagnostic, ...] = ()


@runtime_checkable
class AdoptionAdapter(Protocol):
    """Read adapter inputs within the caller's authorized scope without network I/O."""

    def probe(self, request: AdoptionInput) -> AdapterProbe: ...

    def scan(self, request: AdoptionInput, *, format: AdoptionFormat) -> AdoptionBatch: ...


class AdoptionDisposition(StrEnum):
    LOCAL = "local"
    PUBLIC = "public"
    UNRESOLVED = "unresolved"


@dataclass(frozen=True, slots=True)
class AdoptionMatch:
    entry: AdoptionEntry
    disposition: AdoptionDisposition
    content: Content | None = None
    source: Source | None = None
    diagnostics: tuple[Diagnostic, ...] = ()


@dataclass(frozen=True, slots=True)
class AdoptionPlan:
    request: AdoptionInput
    matches: tuple[AdoptionMatch, ...]
    diagnostics: tuple[Diagnostic, ...] = ()


@runtime_checkable
class AdoptionEngine(Protocol):
    """Verify bytes before adopting existing files at their original paths."""

    def plan(self, request: AdoptionInput, *, policy: ExecutionPolicy) -> AdoptionPlan: ...

    def adopt(self, plan: AdoptionPlan, *, policy: ExecutionPolicy) -> Snapshot: ...
