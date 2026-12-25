"""Share the Provider port's selector, evidence, and diagnostic rules."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import Iterable
from dataclasses import replace
from fnmatch import fnmatchcase
from pathlib import PurePosixPath
from xml.etree.ElementTree import ParseError

import httpx

from mona.contracts.common import ExecutionPolicy
from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError
from mona.contracts.sources import (
    ChecksumEvidence,
    Distribution,
    DistributionSet,
    EvidenceBasis,
    ResolutionStatus,
    SearchQuery,
    SearchResult,
    TransportLocation,
    UpstreamObservation,
    UpstreamStatus,
)
from mona.core.canonical import ValidationError, placement_path
from mona.core.errors import DataError, SpecError
from mona.core.intent import Request
from mona.core.models import Source

from .metadata import MetadataClient, valid_transport_url

__all__ = [
    "ARCHIVE_METADATA_ERRORS",
    "BaseProvider",
    "MetadataClient",
    "archive_diagnostic",
    "concrete_coordinates",
    "distribution_sample_ids",
    "member_matches",
    "sample_matches",
    "select_distributions",
    "valid_transport_url",
]

# These are the provider families recognized by the Wave 1 Pending validator.
PROVIDER_ALIASES = {
    "geo_reads": "geo",
    "geo-reads": "geo",
    "geo_supp": "geo_supplementary",
    "geo-supp": "geo_supplementary",
    "geo-supplementary": "geo_supplementary",
    "geo_supplementary_files": "geo_supplementary",
    "geo-supplementary-files": "geo_supplementary",
    "ncbi_sra": "ncbi",
    "ncbi-sra": "ncbi",
    "ncbi_reads": "ncbi",
    "ncbi-reads": "ncbi",
    "sra": "ncbi",
}

_RUN = re.compile(r"[SED]RR[0-9]+")
_SAMPLE_NAMESPACES = tuple(map(re.compile, (r"GSM[0-9]+", r"SAM(?:N|EA|D)[0-9]+", r"[SED]RS[0-9]+")))
ARCHIVE_METADATA_ERRORS = (httpx.HTTPError, httpx.InvalidURL, DataError, OSError, ValueError, ParseError)


def canonical_provider_name(name: str) -> str:
    return PROVIDER_ALIASES.get(name, name)


def concrete_coordinates(source: Source) -> tuple[str, ...]:
    """Identify the exact distribution independently of its transient location."""
    provider = canonical_provider_name(source.provider)
    if provider == "url":
        return provider, source.url
    if provider == "local":
        return (provider,)
    return provider, source.accession, source.distribution, source.member


def distribution_sample_ids(distribution: Distribution) -> frozenset[str]:
    """Return archive Sample, BioSample, and GEO Sample identifiers."""
    samples = {distribution.source.metadata.get(key) for key in ("geo_sample", "biosample", "archive_sample")}
    if distribution.reads is not None:
        samples.update((distribution.reads.archive_sample, distribution.reads.geo_sample))
        samples.update(getattr(distribution.reads, "geo_samples", ()))
    samples.update(distribution.source.geo_samples)
    accession = distribution.source.accession
    if accession and any(pattern.fullmatch(accession) for pattern in _SAMPLE_NAMESPACES):
        samples.add(accession)
    return frozenset(samples - {None})


def sample_matches(requested: tuple[str, ...], identifiers: Iterable[str]) -> bool:
    """Use OR within an accession namespace and AND across namespaces."""
    remaining = set(requested)
    recorded = set(identifiers)
    for pattern in _SAMPLE_NAMESPACES:
        group = {value for value in remaining if pattern.fullmatch(value)}
        if group and group.isdisjoint(recorded):
            return False
        remaining.difference_update(group)
    return not remaining or not remaining.isdisjoint(recorded)


def _distribution_run(distribution: Distribution) -> str | None:
    if distribution.reads is not None and distribution.reads.run is not None:
        return distribution.reads.run
    source = distribution.source
    if run := source.metadata.get("run"):
        return run
    return source.accession if source.accession and _RUN.fullmatch(source.accession) else None


def _matches_glob(member: str, pattern: str) -> bool:
    return fnmatchcase(member, pattern) or (
        "/" not in pattern and fnmatchcase(PurePosixPath(member).name, pattern)
    )


def member_matches(request: Request, member: str | None) -> bool:
    """Match the exact members and include/exclude glob predicates."""
    return (
        (not request.members or member in request.members)
        and (not request.include or (member is not None and any(
            _matches_glob(member, pattern) for pattern in request.include
        )))
        and not (member is not None and any(_matches_glob(member, pattern) for pattern in request.exclude))
    )


def _matches_selectors(request: Request, distribution: Distribution) -> bool:
    return (
        member_matches(request, distribution.source.member)
        and (not request.runs or _distribution_run(distribution) in request.runs)
        and (not request.samples or sample_matches(request.samples, distribution_sample_ids(distribution)))
    )


def _diag(
    request: Request, code: ErrorCode, message: str, *, retryable: bool | None = None,
) -> Diagnostic:
    return Diagnostic(code, message, request_key=request.key, retryable=retryable)


def _coalesce(distributions: Iterable[Distribution]) -> tuple[tuple[Distribution, ...], bool]:
    members: dict[tuple[tuple[str, ...], str | None], Distribution] = {}
    conflicts = set()
    for item in distributions:
        key = (concrete_coordinates(item.source), item.occurrence_key)
        if members.setdefault(key, item) != item:
            conflicts.add(key)
    return tuple(item for key, item in members.items() if key not in conflicts), bool(conflicts)


def _with_expectations(request: Request, distribution: Distribution) -> Distribution:
    """Retain requested digests as expectations while checking available archive evidence."""
    checksums = distribution.evidence.checksums
    for algorithm, expected in request.expected_checksums.items():
        known = {e.checksum for e in checksums if e.algorithm == algorithm and e.basis in {
            EvidenceBasis.CURRENT_UPSTREAM, EvidenceBasis.MEASURED_BYTES,
        }}
        if algorithm in distribution.source.checksums:
            known.add(distribution.source.checksums[algorithm])
        if known - {expected}:
            raise OperationError(_diag(
                request, ErrorCode.CONTENT_MISMATCH, "Observed distribution checksums conflict with the request.",
            ))
        expectation = ChecksumEvidence(algorithm, expected, EvidenceBasis.USER_EXPECTATION)
        if expectation not in checksums:
            checksums += (expectation,)
    path = request.output or distribution.suggested_path or distribution.source.member
    if request.output is None and request.placement is not None:
        path = f"{request.placement}/{path}" if path is not None else None
    if path is not None:
        placement_path(path)
    return replace(distribution, suggested_path=path, evidence=replace(distribution.evidence, checksums=checksums))


def select_distributions(
    request: Request, result: DistributionSet, *, apply_expectations: bool = True,
) -> DistributionSet:
    """Apply the selectors shared by archive providers.

    A Run ID, a member path, and the proposed installation path describe
    different fields. A nonempty explicit selector that fails to match an
    available member contributes a diagnostic. A single-output request must
    select only one distribution. Metadata never supplies a Content pin.
    """
    if result.request_key != request.key:
        raise ValidationError("Provider returned a distribution set for another request.")
    if not result.distributions and result.status is not ResolutionStatus.COMPLETE:
        return replace(result, status=ResolutionStatus.UNKNOWN) if result.status is ResolutionStatus.PARTIAL else result

    distributions, conflicts = _coalesce(
        item for item in result.distributions if _matches_selectors(request, item)
    )
    diagnostics = list(result.diagnostics)
    status = result.status
    if conflicts:
        diagnostics.append(_diag(
            request, ErrorCode.SOURCE_AMBIGUOUS, "Conflicting metadata identifies the same distribution member.",
        ))
        status = ResolutionStatus.PARTIAL if distributions else ResolutionStatus.UNKNOWN
    elif not distributions:
        diagnostics.append(_diag(request, ErrorCode.TARGET_NOT_FOUND, "No distribution matched the request."))
        if status is ResolutionStatus.COMPLETE:
            status = ResolutionStatus.UNAVAILABLE
        elif status is ResolutionStatus.PARTIAL:
            status = ResolutionStatus.UNKNOWN
    else:
        missing_members = set(request.members) - {item.source.member for item in distributions}
        missing_runs = set(request.runs) - {_distribution_run(item) for item in distributions}
        missing_samples = set(request.samples).difference(
            *(distribution_sample_ids(item) for item in distributions)
        )
        missing_includes = any(
            not any(item.source.member is not None and _matches_glob(item.source.member, pattern) for item in distributions)
            for pattern in request.include
        )
        if missing_members or missing_runs or missing_samples or missing_includes:
            diagnostic = _diag(
                request, ErrorCode.RESOLUTION_INCOMPLETE,
                "The archive did not supply every explicitly selected member, Run, sample, or include match.",
            )
            if diagnostic not in diagnostics:
                diagnostics.append(diagnostic)
            status = ResolutionStatus.PARTIAL
    if apply_expectations:
        if (request.output is not None or request.expected_checksums) and (conflicts or len(distributions) > 1):
            diagnostics.append(_diag(
                request, ErrorCode.SOURCE_AMBIGUOUS, "A single-file request resolved to multiple distributions.",
            ))
            return DistributionSet(request.key, ResolutionStatus.UNKNOWN, (), tuple(diagnostics))
        distributions = tuple(_with_expectations(request, item) for item in distributions)
    return DistributionSet(request.key, status, distributions, tuple(diagnostics))


def archive_diagnostic(error: Exception, *, request: Request | None = None) -> Diagnostic:
    """Project public information from archive failures without retaining exception text."""
    if isinstance(error, OperationError):
        diagnostic = error.diagnostic
        if request is not None and diagnostic.request_key is None:
            return replace(diagnostic, request_key=request.key)
        return diagnostic

    arguments = {"request_key": request.key if request is not None else None}
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        if status in {404, 410}:
            return Diagnostic(ErrorCode.TARGET_NOT_FOUND, "The archive member was not found.", **arguments)
        if status in {401, 403, 451}:
            return Diagnostic(ErrorCode.PRIVACY_RESTRICTION, "The archive member is not publicly accessible.", **arguments)
        if status in {408, 429} or 500 <= status <= 599:
            return Diagnostic(ErrorCode.SOURCE_UNAVAILABLE, "The archive temporarily failed to respond.",
                              retryable=True, **arguments)
        return Diagnostic(ErrorCode.SOURCE_UNAVAILABLE, "The archive rejected the metadata request.", **arguments)
    if isinstance(error, (httpx.RequestError, TimeoutError, ConnectionError)):
        return Diagnostic(ErrorCode.SOURCE_UNAVAILABLE, "The archive metadata endpoint could not be reached.",
                          retryable=True, **arguments)
    if isinstance(error, SpecError):
        return Diagnostic(ErrorCode.INVALID_SELECTION, "The archive selector is invalid or unsupported.", **arguments)
    return Diagnostic(ErrorCode.SOURCE_UNVERIFIED, "The archive metadata could not be interpreted.", **arguments)


def _from_observation(source: Source, current: Distribution | None) -> UpstreamObservation:
    if current is None:
        return UpstreamObservation(
            source, UpstreamStatus.DISTRIBUTION_REMOVED, diagnostics=(
                Diagnostic(ErrorCode.TARGET_NOT_FOUND, "The concrete distribution member is absent."),
            ),
        )
    observed = current.source
    if concrete_coordinates(source) != concrete_coordinates(observed):
        return UpstreamObservation(
            source, UpstreamStatus.UNKNOWN, diagnostics=(
                Diagnostic(ErrorCode.SOURCE_UNVERIFIED, "The archive response identifies a different distribution."),
            ),
        )
    upstream = dict(observed.checksums)
    upstream.update({
        checksum.algorithm: checksum.checksum for checksum in current.evidence.checksums
        if checksum.basis is EvidenceBasis.CURRENT_UPSTREAM
    })
    bsd_mismatch = (source.bsd_checksum is not None and current.evidence.bsd_checksum is not None
                    and source.bsd_checksum != current.evidence.bsd_checksum)
    if bsd_mismatch or any(
        expected != upstream[algorithm] for algorithm, expected in source.checksums.items() if algorithm in upstream
    ):
        status = UpstreamStatus.CHECKSUM_CHANGED
    elif source.url != observed.url:
        status = UpstreamStatus.LOCATOR_CHANGED
    elif (any(source.metadata.get(field) != observed.metadata[field] for field in observed.metadata)
          or (observed.geo_samples and source.geo_samples != observed.geo_samples)
          or (observed.geo_series_accessions and source.geo_series_accessions != observed.geo_series_accessions)):
        status = UpstreamStatus.METADATA_CHANGED
    else:
        status = UpstreamStatus.AVAILABLE
    return UpstreamObservation(source, status, current)


def _offline() -> OperationError:
    return OperationError(Diagnostic(ErrorCode.OFFLINE, "Offline policy forbids archive metadata requests."))


class BaseProvider(ABC):
    """Implement archive-specific lookups and leave common port policy here."""

    name: str
    requires_network = True

    def __init__(self, client: MetadataClient | None = None) -> None:
        self.client = client if client is not None else MetadataClient()
        self._owns_client = client is None

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def _check_provider(self, provider: str) -> None:
        if canonical_provider_name(provider) != canonical_provider_name(self.name):
            raise OperationError(Diagnostic(ErrorCode.INVALID_SELECTION, "The provider does not own this selector."))

    def _check_network(self, policy: ExecutionPolicy) -> None:
        if self.requires_network and not policy.network_allowed:
            raise _offline()

    def search(self, query: SearchQuery, *, policy: ExecutionPolicy) -> SearchResult:
        try:
            self._check_network(policy)
            return self._search(query, policy=policy)
        except (OperationError, *ARCHIVE_METADATA_ERRORS) as error:
            return SearchResult((), diagnostics=(archive_diagnostic(error),))

    def resolve(self, request: Request, *, policy: ExecutionPolicy) -> DistributionSet:
        try:
            self._check_provider(request.provider)
            self._check_network(policy)
            return select_distributions(request, self._resolve(request, policy=policy))
        except (OperationError, *ARCHIVE_METADATA_ERRORS) as error:
            diagnostic = archive_diagnostic(error, request=request)
            status = ResolutionStatus.UNKNOWN if diagnostic.code in {
                ErrorCode.OFFLINE, ErrorCode.SOURCE_AMBIGUOUS, ErrorCode.SOURCE_UNVERIFIED,
            } or diagnostic.retryable else ResolutionStatus.UNAVAILABLE
            return DistributionSet(request.key, status, (), (diagnostic,))

    def inspect(
        self, sources: tuple[Source, ...], *, policy: ExecutionPolicy,
    ) -> tuple[UpstreamObservation, ...]:
        return tuple(self._observe(source, policy=policy) for source in sources)

    def _observe(self, source: Source, *, policy: ExecutionPolicy) -> UpstreamObservation:
        try:
            self._check_provider(source.provider)
            self._check_network(policy)
            current = self._inspect(source, policy=policy)
        except (OperationError, *ARCHIVE_METADATA_ERRORS) as error:
            diagnostic = archive_diagnostic(error)
            status = UpstreamStatus.DISTRIBUTION_REMOVED if diagnostic.code is ErrorCode.TARGET_NOT_FOUND else (
                UpstreamStatus.UNKNOWN
            )
            return UpstreamObservation(source, status, diagnostics=(diagnostic,))
        if isinstance(current, UpstreamObservation):
            if concrete_coordinates(current.source) != concrete_coordinates(source) or (
                current.current is not None
                and concrete_coordinates(current.current.source) != concrete_coordinates(source)
            ):
                return UpstreamObservation(source, UpstreamStatus.UNKNOWN, diagnostics=(
                    Diagnostic(ErrorCode.SOURCE_UNVERIFIED, "The archive response identifies a different distribution."),
                ))
            return replace(current, source=source)
        return _from_observation(source, current)

    def locate(
        self, source: Source, *, policy: ExecutionPolicy, public_only: bool = False,
    ) -> tuple[TransportLocation, ...]:
        self._check_provider(source.provider)
        self._check_network(policy)
        try:
            locations = self._locations(source, policy=policy, public_only=public_only)
        except ARCHIVE_METADATA_ERRORS as error:
            raise OperationError(archive_diagnostic(error)) from None
        allowed = tuple(
            location for location in locations
            if valid_transport_url(location.url) and (not public_only or location.anonymous)
        )
        if not allowed:
            if locations:
                raise OperationError(Diagnostic(ErrorCode.PRIVACY_RESTRICTION, "No authorized transfer location is available."))
            raise OperationError(Diagnostic(ErrorCode.SOURCE_UNAVAILABLE, "The concrete member has no transfer location."))
        return allowed

    def _search(self, query: SearchQuery, *, policy: ExecutionPolicy) -> SearchResult:
        return SearchResult((), diagnostics=(
            Diagnostic(ErrorCode.INVALID_SELECTION, "This provider has no searchable archive catalogue."),
        ))

    @abstractmethod
    def _resolve(self, request: Request, *, policy: ExecutionPolicy) -> DistributionSet: ...

    @abstractmethod
    def _inspect(
        self, source: Source, *, policy: ExecutionPolicy,
    ) -> Distribution | UpstreamObservation | None: ...

    @abstractmethod
    def _locations(
        self, source: Source, *, policy: ExecutionPolicy, public_only: bool,
    ) -> tuple[TransportLocation, ...]: ...
