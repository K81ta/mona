"""Providers for Zenodo record versions, directly declared URLs, and local files."""

from __future__ import annotations

import ftplib
import posixpath
import re
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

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
from mona.core.canonical import ValidationError, integer, placement_path
from mona.core.errors import SpecError
from mona.core.intent import Request
from mona.core.models import CHECKSUM_LENGTHS, Source, portable_text

from .common import BaseProvider, select_distributions, valid_transport_url
from .external_metadata import HttpMetadata, read_head

_ZENODO_RECORDS = "https://zenodo.org/api/records"
_RECORD_ID = re.compile(r"[1-9][0-9]*")
_ZENODO_DISTRIBUTION = "files"


def _invalid(message: str) -> OperationError:
    return OperationError(Diagnostic(ErrorCode.INVALID_SELECTION, message))


def _unverified(message: str) -> OperationError:
    return OperationError(Diagnostic(ErrorCode.SOURCE_UNVERIFIED, message))


def _unavailable(message: str) -> OperationError:
    return OperationError(Diagnostic(ErrorCode.SOURCE_UNAVAILABLE, message))


def _restricted(message: str) -> OperationError:
    return OperationError(Diagnostic(ErrorCode.PRIVACY_RESTRICTION, message))


def _checksums(values: tuple[tuple[str, str], ...]) -> tuple[ChecksumEvidence, ...]:
    return tuple(ChecksumEvidence(name, digest, EvidenceBasis.CURRENT_UPSTREAM) for name, digest in values)


def _record_id(value: object) -> str | None:
    if type(value) is int:
        value = str(value)
    return value if isinstance(value, str) and _RECORD_ID.fullmatch(value) else None


_DOI = re.compile(r"10\.5281/zenodo\.([1-9][0-9]*)", re.IGNORECASE)
_RECORD_PATH = re.compile(r"/records?/([1-9][0-9]*)/?")


def _target_id(target):
    if isinstance(target, str) and not any(char.isspace() or ord(char) < 32 for char in target):
        if _RECORD_ID.fullmatch(target):
            return target
        doi = target[4:] if target[:4].casefold() == "doi:" else target
        if match := _DOI.fullmatch(doi):
            return match[1]
        try:
            url = urlsplit(target)
        except ValueError:
            url = None
        if url and url.scheme in ("http", "https") and not (url.query or url.fragment):
            if url.netloc.lower() == "doi.org" and (match := _DOI.fullmatch(url.path[1:])):
                return match[1]
            if url.netloc.lower() == "zenodo.org" and (match := _RECORD_PATH.fullmatch(url.path)):
                return match[1]
    raise SpecError("Zenodo target must be a numeric record ID, a Zenodo DOI or a Zenodo record URL")


def _target(value: str | None) -> str:
    try:
        return _target_id(value)
    except SpecError:
        raise _invalid("Zenodo requires a record ID, Zenodo DOI, or Zenodo record URL.") from None


def _public_record(payload: dict) -> bool:
    access = payload.get("access")
    metadata = payload.get("metadata")
    if (access is not None and not isinstance(access, dict)) or (metadata is not None and not isinstance(metadata, dict)):
        raise _unverified("Zenodo returned unrecognized record access metadata.")
    access = access or {}
    metadata = metadata or {}
    embargo = access.get("embargo")
    if embargo is not None and not isinstance(embargo, dict):
        raise _unverified("Zenodo returned unrecognized embargo metadata.")
    return (access.get("record") in (None, "public") and access.get("files") in (None, "public")
            and access.get("status") in (None, "open") and not (embargo or {}).get("active")
            and metadata.get("access_right") in (None, "open"))


def _portable(value: object) -> str | None:
    try:
        return portable_text(value)
    except ValidationError:
        return None


@dataclass(frozen=True, slots=True)
class _Record:
    accession: str
    concept: str | None
    version: str
    title: str | None
    selector: str | None = None

    @property
    def metadata(self) -> dict[str, str]:
        values = {"release": self.accession, "version": self.version}
        if self.title is not None:
            values["title"] = self.title
        if alias := self.selector or self.concept:
            values["concept_accession"] = alias
        return values


@dataclass(frozen=True, slots=True)
class _File:
    member: str
    size: int | None
    checksums: tuple[tuple[str, str], ...]
    url: str


def _file(entry: dict, member: str) -> _File:
    access = entry.get("access")
    if access is not None and not isinstance(access, dict):
        raise _unverified("Zenodo returned unrecognized file access metadata.")
    if (access or {}).get("hidden") is True:
        raise _restricted("Zenodo hides the file from public access.")
    if entry.get("status") != "completed":
        raise _unavailable("A Zenodo file is incomplete.")
    links = entry.get("links")
    url = links.get("content") if isinstance(links, dict) else None
    if not isinstance(url, str) or not url:
        raise _unavailable("A Zenodo file is missing its content locator.")
    if not valid_transport_url(url):
        raise _unverified("Zenodo returned an invalid content locator.")
    size = entry.get("size")
    raw = entry.get("checksum")
    checksums: tuple[tuple[str, str], ...] = ()
    try:
        if size is not None:
            integer(size)
        if raw is not None:
            name, separator, digest = raw.lower().partition(":") if isinstance(raw, str) else ("", "", "")
            if not separator or name not in CHECKSUM_LENGTHS:
                raise ValidationError("Invalid Zenodo checksum")
            checksums = ((name, digest),)
            _checksums(checksums)
    except ValidationError:
        raise _unverified("Zenodo returned an invalid file size or checksum.") from None
    return _File(member, size, checksums, url)


def _zenodo_distribution(record: _Record, member: str, file: _File | None = None) -> Distribution:
    checksums = file.checksums if file else ()
    source = Source("zenodo", record.accession, _ZENODO_DISTRIBUTION, member,
                    metadata=record.metadata, checksums=dict(checksums))
    return Distribution(
        source,
        DistributionEvidence(file.size if file else None, _checksums(checksums),
                             immutable_version=True, current_version_confirmed=True),
        suggested_path=placement_path(f"{record.accession}/{member}"),
    )


class ZenodoProvider(BaseProvider):
    name = "zenodo"

    def _json(self, path: str) -> dict:
        response = self.client.get(f"{_ZENODO_RECORDS}/{path}")
        try:
            data = response.json()
        except (ValueError, RecursionError):
            raise _unverified("Zenodo returned invalid JSON metadata.") from None
        if not isinstance(data, dict):
            raise _unverified("Zenodo returned unrecognized JSON metadata.")
        return data

    def _record(self, requested: str, *, pinned: bool = False) -> _Record:
        payload = self._json(requested)
        accession = _record_id(payload.get("id"))
        if accession is None:
            raise _unverified("Zenodo did not identify a concrete record version.")
        if pinned and accession != requested:
            raise OperationError(Diagnostic(ErrorCode.SOURCE_CHANGED, "A Zenodo concrete record now resolves to another version."))
        if not _public_record(payload):
            raise _restricted("Zenodo does not provide public files for this record.")
        metadata = payload.get("metadata") or {}
        concept = _record_id(payload.get("conceptrecid"))
        if not concept and isinstance(payload.get("parent"), dict):
            concept = _record_id(payload["parent"].get("id"))
        if requested not in {accession, concept}:
            raise _unverified("Zenodo did not substantiate the requested record alias.")
        return _Record(accession, concept, _portable(metadata.get("version")) or accession, _portable(metadata.get("title")))

    def _entries(self, accession: str, *, exact_members=()) -> tuple[dict[str, dict], bool]:
        payload = self._json(f"{accession}/files")
        if payload.get("enabled") is False:
            raise _unavailable("The Zenodo record does not provide a public file list.")
        entries = payload.get("entries")
        if not isinstance(entries, list):
            raise _unverified("Zenodo returned an unrecognized file list.")
        files: dict[str, dict] = {}
        ambiguous = set()
        invalid = False
        exact = {member.casefold() for member in exact_members}
        matched = set()
        for entry in entries:
            member = entry.get("key") if isinstance(entry, dict) else None
            try:
                placement_path(f"{accession}/{member}" if isinstance(member, str) else "")
            except ValidationError:
                if isinstance(member, str) and exact and (
                    posixpath.normpath(unquote(member).replace("\\", "/")).casefold() in exact
                ):
                    raise _unverified("An invalid Zenodo key aliases a requested member.") from None
                invalid = True
                continue
            if exact and (alias := member.casefold()) in exact:
                if alias in matched:
                    raise _unverified("Zenodo returned ambiguous keys for a requested member.")
                matched.add(alias)
            if member in files:
                ambiguous.add(member)
                invalid = True
            files[member] = entry
        for member in ambiguous:
            del files[member]
        return files, invalid

    def _search(self, query: SearchQuery, *, policy: ExecutionPolicy) -> SearchResult:
        if query.cursor is not None or query.distribution not in {None, _ZENODO_DISTRIBUTION}:
            raise _invalid("Zenodo search accepts a single record selector.")
        record = self._record(_target(query.query))
        return SearchResult((SearchHit(self.name, record.accession, record.title),))

    def _resolve(self, request: Request, *, policy: ExecutionPolicy) -> DistributionSet:
        if request.distribution not in {None, _ZENODO_DISTRIBUTION} or request.assembly or request.runs or request.samples:
            raise _invalid("Zenodo accepts record, release, and file selectors.")
        accession = _target(request.accession) if request.accession is not None else None
        explicit_release = _record_id(request.release)
        if accession is None and explicit_release is None:
            raise _invalid("A Zenodo version label requires a record selector.")
        record = self._record(explicit_release or accession, pinned=explicit_release is not None)
        if explicit_release is not None and accession not in {None, record.accession, record.concept}:
            raise _invalid("The selected Zenodo version does not belong to the requested record.")
        if request.release not in {None, record.accession, record.version}:
            raise OperationError(Diagnostic(ErrorCode.TARGET_NOT_FOUND, "The requested Zenodo release label does not match the resolved record."))
        if request.accession not in {None, record.accession}:
            # Retain the exact Intent selector as an alias of the proven version.
            record = _Record(record.accession, record.concept, record.version, record.title, request.accession)
        entries, invalid = self._entries(record.accession, exact_members=request.members)
        diagnostics = []
        if invalid:
            diagnostics.append(Diagnostic(ErrorCode.SOURCE_UNVERIFIED, "The Zenodo file list contains invalid or ambiguous keys.",
                                          Severity.WARNING, request_key=request.key))
        if not entries:
            code = ErrorCode.SOURCE_UNVERIFIED if invalid else ErrorCode.SOURCE_UNAVAILABLE
            raise OperationError(Diagnostic(code, "Zenodo returned no registrable files for the record."))
        candidates = tuple(_zenodo_distribution(record, member) for member in sorted(entries))
        exact = bool(request.members) and set(request.members) <= entries.keys()
        status = ResolutionStatus.PARTIAL if invalid and not exact else ResolutionStatus.COMPLETE
        selected = select_distributions(
            request, DistributionSet(request.key, status, candidates, tuple(diagnostics)), apply_expectations=False,
        )
        resolved = []
        unknown = False
        unavailable = False
        diagnostics = list(selected.diagnostics)
        for candidate in selected.distributions:
            member = candidate.source.member
            try:
                file = _file(entries[member], member)
                resolved.append(_zenodo_distribution(record, member, file))
                if file.size is None:
                    diagnostic = Diagnostic(ErrorCode.UNKNOWN_SIZE, "Zenodo did not provide an exact file size.",
                                            Severity.WARNING, request_key=request.key)
                    if diagnostic not in diagnostics:
                        diagnostics.append(diagnostic)
            except OperationError as exc:
                diagnostic = exc.diagnostic
                diagnostics.append(Diagnostic(diagnostic.code, diagnostic.message, request_key=request.key))
                unknown |= diagnostic.code == ErrorCode.SOURCE_UNVERIFIED
                unavailable |= diagnostic.code in {ErrorCode.SOURCE_UNAVAILABLE, ErrorCode.PRIVACY_RESTRICTION}
        status = ResolutionStatus.UNKNOWN if invalid and not selected.distributions else selected.status
        if unknown or unavailable:
            status = ResolutionStatus.PARTIAL if resolved else (
                ResolutionStatus.UNKNOWN if unknown else ResolutionStatus.UNAVAILABLE
            )
        return DistributionSet(request.key, status, tuple(resolved), tuple(diagnostics))

    def _concrete_file(self, source: Source) -> tuple[_Record, _File | None]:
        if not _record_id(source.accession) or source.distribution != _ZENODO_DISTRIBUTION or source.member is None:
            raise _invalid("Expected a concrete Zenodo record version and file member.")
        record = self._record(source.accession, pinned=True)
        alias = source.metadata.get("concept_accession")
        if alias is not None:
            try:
                if _target(alias) in {record.accession, record.concept}:
                    record = _Record(record.accession, record.concept, record.version, record.title, alias)
            except OperationError:
                pass
        entries, invalid = self._entries(record.accession, exact_members=(source.member,))
        entry = entries.get(source.member)
        if entry is None and invalid:
            raise _unverified("The requested Zenodo member could not be established from an incomplete file list.")
        return record, _file(entry, source.member) if entry is not None else None

    def _inspect(self, source: Source, *, policy: ExecutionPolicy) -> Distribution | None:
        record, file = self._concrete_file(source)
        return _zenodo_distribution(record, file.member, file) if file else None

    def _locations(
        self, source: Source, *, policy: ExecutionPolicy, public_only: bool,
    ) -> tuple[TransportLocation, ...]:
        _, file = self._concrete_file(source)
        return (TransportLocation(file.url),) if file else ()


def _url_path(url: str) -> str:
    try:
        member = unquote(urlsplit(url).path.rsplit("/", 1)[-1], errors="strict")
        if "/" not in member:
            return placement_path(member)
    except (ValidationError, ValueError, UnicodeError):
        pass
    return "download"


def _ftp_path(url: str) -> str:
    try:
        path = unquote(urlsplit(url).path, errors="strict")
    except UnicodeError:
        raise _invalid("The direct FTP URL has an invalid file path.") from None
    if not path or path.endswith("/"):
        raise _invalid("The direct FTP URL requires a file path.")
    return path


def _ftp_size(url: str) -> HttpMetadata | None:
    parts = urlsplit(url)
    path = _ftp_path(url)
    try:
        with ftplib.FTP(timeout=30.0) as connection:
            connection.connect(parts.hostname, parts.port or 21)
            connection.login()
            connection.voidcmd("TYPE I")
            size = connection.size(path)
        return HttpMetadata(size=integer(size)) if size is not None else None
    except ftplib.error_perm as exc:
        code = str(exc)[:3]
        if code in {"500", "501", "502", "504"}:
            return None
        raise _unavailable("The FTP server did not allow anonymous access to the requested file metadata.") from None
    except (*ftplib.all_errors, ValidationError):
        raise _unverified("The FTP server did not provide usable file metadata.") from None


def _url_distribution(url: str, metadata: HttpMetadata) -> Distribution:
    return Distribution(Source("url", url=url, checksums=dict(metadata.checksums)),
                        DistributionEvidence(metadata.size, _checksums(metadata.checksums)),
                        suggested_path=_url_path(url))


class UrlProvider(BaseProvider):
    name = "url"

    def _metadata(self, url: str) -> HttpMetadata | None:
        if urlsplit(url).scheme == "ftp":
            return _ftp_size(url)
        try:
            response = self.client.head(url)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in {405, 501}:
                return None
            raise
        return read_head(response) if response.status_code == 200 else None

    def _resolve(self, request: Request, *, policy: ExecutionPolicy) -> DistributionSet:
        metadata = self._metadata(request.url) or HttpMetadata()
        diagnostics = () if metadata.size is not None else (
            Diagnostic(ErrorCode.UNKNOWN_SIZE, "The direct URL did not provide an exact file size.",
                       Severity.WARNING, request_key=request.key),
        )
        return DistributionSet(request.key, ResolutionStatus.COMPLETE, (_url_distribution(request.url, metadata),), diagnostics)

    def _inspect(self, source: Source, *, policy: ExecutionPolicy) -> Distribution | None:
        try:
            metadata = self._metadata(source.url)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in {404, 410}:
                return None
            raise
        if metadata is None:
            raise _unverified("The direct URL did not provide representation metadata.")
        return _url_distribution(source.url, metadata)

    def _locations(
        self, source: Source, *, policy: ExecutionPolicy, public_only: bool,
    ) -> tuple[TransportLocation, ...]:
        if urlsplit(source.url).scheme == "ftp":
            _ftp_path(source.url)
        return (TransportLocation(source.url),)


class LocalProvider(BaseProvider):
    name = "local"
    requires_network = False

    def _resolve(self, request: Request, *, policy: ExecutionPolicy) -> DistributionSet:
        try:
            path = placement_path(request.path)
        except ValidationError:
            raise OperationError(Diagnostic(ErrorCode.INVALID_PATH, "The local request path is reserved for project metadata.")) from None
        return DistributionSet(request.key, ResolutionStatus.COMPLETE, (Distribution(Source("local"), suggested_path=path),))

    def _inspect(self, source: Source, *, policy: ExecutionPolicy) -> Distribution | None:
        raise OperationError(Diagnostic(ErrorCode.LOCAL_CONTENT_REQUIRED, "The local input requires separately supplied bytes."))

    def _locations(
        self, source: Source, *, policy: ExecutionPolicy, public_only: bool,
    ) -> tuple[TransportLocation, ...]:
        raise OperationError(Diagnostic(ErrorCode.LOCAL_CONTENT_REQUIRED, "The local input has no public acquisition location."))
