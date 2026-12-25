"""NCBI GEO Series and Sample supplementary file distributions."""

from __future__ import annotations

import re
from html.parser import HTMLParser
from urllib.parse import quote, unquote, urljoin, urlsplit

import httpx

from mona.contracts.common import ExecutionPolicy
from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError, Severity
from mona.contracts.sources import (
    ChecksumEvidence,
    Distribution,
    DistributionEvidence,
    DistributionSet,
    EvidenceBasis,
    ResolutionStatus,
    SearchHit,
    SearchQuery,
    SearchResult,
    TransportLocation,
)
from mona.core.canonical import ValidationError, placement_path, relative_path
from mona.core.intent import Request
from mona.core.models import Source, portable_text

from .common import (
    ARCHIVE_METADATA_ERRORS,
    BaseProvider,
    archive_diagnostic,
    select_distributions,
)
from .external_metadata import HttpMetadata, read_head

_ACCESSION = re.compile(r"(GSE|GSM)([1-9][0-9]*)")
_VIEWER = "https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi"
_HOST = "https://ftp.ncbi.nlm.nih.gov"
_KIND = {"GSE": "series", "GSM": "samples"}
_DISTRIBUTION = "supplementary"


def _geo_accession(value: str | None) -> str:
    if value is None or not _ACCESSION.fullmatch(value):
        raise OperationError(Diagnostic(ErrorCode.INVALID_ARGUMENT, "GEO requires a GSE or GSM accession."))
    return value


def _directory(accession: str) -> str:
    prefix, digits = _ACCESSION.fullmatch(accession).groups()
    return f"{_HOST}/geo/{_KIND[prefix]}/{prefix}{digits[:-3]}nnn/{accession}/suppl/"


class _IndexLinks(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links: set[str] = set()

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.links.update(value for name, value in attrs if name == "href" and value)


def _parse_members(directory: str, html: str) -> tuple[tuple[str, ...], bool]:
    base = urlsplit(directory)
    if f"Index of {base.path.rstrip('/')}" not in html:
        raise OperationError(Diagnostic(ErrorCode.SOURCE_UNVERIFIED, "GEO returned an unrecognized directory listing."))
    parser = _IndexLinks()
    parser.feed(html)
    parser.close()
    members: set[str] = set()
    invalid = False
    for href in parser.links:
        try:
            target = urlsplit(urljoin(directory, href))
            if (target.netloc != base.netloc or target.scheme != base.scheme or target.query or target.fragment
                    or not target.path.startswith(base.path) or target.path.endswith("/")):
                continue
            member = unquote(target.path.removeprefix(base.path), errors="strict")
            # GEO publishes files directly under the accession's supplementary directory.
            if "/" in member:
                invalid = True
                continue
            members.add(relative_path(member))
        except (ValidationError, ValueError, UnicodeError):
            invalid = True
    return tuple(sorted(members)), invalid


def _distribution(accession: str, member: str, head: HttpMetadata | None = None) -> Distribution:
    head = head or HttpMetadata()
    origin = "geo_series" if accession.startswith("GSE") else "geo_sample"
    source = Source(
        "geo_supplementary", accession, _DISTRIBUTION, member,
        metadata={origin: accession}, checksums=dict(head.checksums),
    )
    evidence = DistributionEvidence(
        size=head.size,
        checksums=tuple(ChecksumEvidence(name, checksum, EvidenceBasis.CURRENT_UPSTREAM)
                        for name, checksum in head.checksums),
    )
    return Distribution(source, evidence, suggested_path=placement_path(f"{accession}/{member}"))


class GeoSupplementaryProvider(BaseProvider):
    name = "geo_supplementary"

    def _record_title(self, accession: str) -> str | None:
        response = self.client.get(_VIEWER, {"acc": accession, "targ": "self", "form": "text", "view": "quick"})
        kind = "Series" if accession.startswith("GSE") else "Sample"
        lines = response.text.splitlines()
        if f"^{kind.upper()} = {accession}" not in lines:
            if "Could not find a public or private accession" in response.text:
                raise OperationError(Diagnostic(ErrorCode.TARGET_NOT_FOUND, "No matching GEO accession is published."))
            if "accession" in response.text.lower() and ("private" in response.text.lower() or "token" in response.text.lower()):
                raise OperationError(Diagnostic(ErrorCode.SOURCE_UNAVAILABLE, "GEO did not expose a public accession record."))
            raise OperationError(Diagnostic(ErrorCode.SOURCE_UNVERIFIED, "GEO returned an unrecognized accession record."))
        title_prefix = f"!{kind}_title = "
        for line in lines:
            if line.startswith(title_prefix):
                try:
                    return portable_text(line.removeprefix(title_prefix))
                except ValidationError:
                    break
        return None

    def _search(self, query: SearchQuery, *, policy: ExecutionPolicy) -> SearchResult:
        if query.cursor is not None or query.distribution not in {None, _DISTRIBUTION}:
            raise OperationError(Diagnostic(ErrorCode.INVALID_ARGUMENT, "GEO supplementary search accepts one accession."))
        accession = _geo_accession(query.query.upper())
        return SearchResult((SearchHit(self.name, accession, self._record_title(accession)),))

    def _listed_members(self, accession: str) -> tuple[tuple[str, ...], bool]:
        directory = _directory(accession)
        try:
            response = self.client.get(directory)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in {404, 410}:
                raise
            self._record_title(accession)
            return (), False
        return _parse_members(directory, response.text)

    @staticmethod
    def _member_url(source: Source) -> str:
        accession = _geo_accession(source.accession)
        if source.distribution != _DISTRIBUTION or source.member is None or "/" in source.member:
            raise OperationError(Diagnostic(ErrorCode.INVALID_SELECTION, "Expected a concrete GEO supplementary member."))
        return _directory(accession) + quote(source.member, safe="")

    def _head(self, url: str) -> HttpMetadata | None:
        try:
            return read_head(self.client.head(url))
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in {405, 501}:
                return None
            raise

    def _resolve(self, request: Request, *, policy: ExecutionPolicy) -> DistributionSet:
        if request.distribution not in {None, _DISTRIBUTION} or request.release or request.assembly or request.runs or request.samples:
            raise OperationError(Diagnostic(ErrorCode.INVALID_SELECTION, "GEO supplementary requests use an accession and file selectors."))
        accession = _geo_accession(request.accession)
        members, invalid = self._listed_members(accession)
        diagnostics = []
        if invalid:
            diagnostics.append(Diagnostic(ErrorCode.INVALID_PATH, "The GEO listing contains an unregistrable member path.",
                                          Severity.WARNING, request_key=request.key))
        candidates = []
        for member in members:
            try:
                candidates.append(_distribution(accession, member))
            except ValidationError:
                diagnostics.append(Diagnostic(ErrorCode.INVALID_PATH, "A GEO supplementary member has a reserved path.",
                                              Severity.WARNING, request_key=request.key))
        if not candidates:
            diagnostics.append(Diagnostic(ErrorCode.SOURCE_UNAVAILABLE, "No GEO supplementary files are available for this accession.",
                                          request_key=request.key))
            return DistributionSet(request.key, ResolutionStatus.UNAVAILABLE, (), tuple(diagnostics))
        status = ResolutionStatus.PARTIAL if diagnostics else ResolutionStatus.COMPLETE
        selected = select_distributions(
            request, DistributionSet(request.key, status, tuple(candidates), tuple(diagnostics)), apply_expectations=False,
        )
        diagnostics = list(selected.diagnostics)
        resolved = []
        missing = False
        unconfirmed = False
        for candidate in selected.distributions:
            try:
                head = self._head(self._member_url(candidate.source))
            except (OperationError, *ARCHIVE_METADATA_ERRORS) as exc:
                diagnostic = archive_diagnostic(exc, request=request)
                if diagnostic.code is ErrorCode.TARGET_NOT_FOUND:
                    diagnostic = Diagnostic(ErrorCode.SOURCE_UNAVAILABLE, "A listed GEO supplementary member is missing.",
                                            request_key=request.key)
                if diagnostic not in diagnostics:
                    diagnostics.append(diagnostic)
                missing = True
                unconfirmed |= diagnostic.retryable or diagnostic.code is ErrorCode.SOURCE_UNVERIFIED
                continue
            observed = _distribution(accession, candidate.source.member, head)
            if observed.evidence.size is None:
                diagnostics.append(Diagnostic(ErrorCode.UNKNOWN_SIZE, "GEO did not provide an exact supplementary file size.",
                                              Severity.WARNING, request_key=request.key))
            resolved.append(observed)
        if missing:
            status = ResolutionStatus.PARTIAL if resolved else (
                ResolutionStatus.UNKNOWN if unconfirmed else ResolutionStatus.UNAVAILABLE
            )
        else:
            status = ResolutionStatus.UNKNOWN if selected.status is ResolutionStatus.PARTIAL and not resolved else selected.status
        return DistributionSet(request.key, status, tuple(resolved), tuple(diagnostics))

    def _inspect(self, source: Source, *, policy: ExecutionPolicy) -> Distribution | None:
        try:
            head = self._head(self._member_url(source))
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in {404, 410}:
                return None
            raise
        if head is None:
            raise OperationError(Diagnostic(ErrorCode.SOURCE_UNVERIFIED, "GEO does not expose HEAD metadata for this supplementary member."))
        return _distribution(source.accession, source.member, head)

    def _locations(
        self, source: Source, *, policy: ExecutionPolicy, public_only: bool,
    ) -> tuple[TransportLocation, ...]:
        url = self._member_url(source)
        head = self._head(url)
        return (TransportLocation(url, head.validator if head else None),)
