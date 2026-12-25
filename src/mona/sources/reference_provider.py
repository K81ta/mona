"""Reference archive adapters for the Source and Provider contracts."""

from __future__ import annotations

import re
from abc import abstractmethod
from collections import Counter
from dataclasses import dataclass, replace
from urllib.parse import quote, urlsplit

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
    SearchResult,
    TransportLocation,
)
from mona.core.canonical import ValidationError, placement_path
from mona.core.intent import Request
from mona.core.models import BsdChecksum, Source, source_url
from mona.core.reference_aliases import (
    REFERENCE_PROVIDERS,
    assembly_matches,
    gencode_version,
)
from mona.sources.archives import (
    catalog_text,
    checksums,
    ensembl,
    gencode,
    ncbi,
    normalized,
    private_head,
)
from mona.sources.common import (
    ARCHIVE_METADATA_ERRORS,
    BaseProvider,
    archive_diagnostic,
    member_matches,
    valid_transport_url,
)
from mona.sources.external_metadata import read_head
from mona.sources.reference_provider_gencode import (
    LIFT_SUFFIX,
    MAPPING,
    mapped_gencode_rows,
)

_ASSEMBLY = re.compile(r"GC[AF]_[0-9]{9}(?:\.[1-9][0-9]*)?")
_RELEASE = re.compile(r"[0-9]{1,4}|[0-9]{4}-(?:0[1-9]|1[0-2])")
_GENCODE = re.compile(r"M?[0-9]+[a-z]?", re.IGNORECASE)
_GENCODE_MAPPED = re.compile(r"[0-9]+[a-z]?lift37", re.IGNORECASE)
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]*")
_FORMATS = frozenset({"fasta", "gtf", "gff3", "embl", "dat", "gbff"})


def _error(code, message):
    return OperationError(Diagnostic(code, message))


def _selector_error():
    return _error(ErrorCode.INVALID_ARGUMENT, "Invalid reference archive selector")


def _compatible(left, right):
    return left is None or right is None or normalized(left) == normalized(right)


def _canonical_gencode(value):
    if (version := gencode_version(value)) is None or (
        not _GENCODE.fullmatch(version) and not _GENCODE_MAPPED.fullmatch(version)
    ):
        raise _selector_error()
    return version


def _versioned_assembly(value):
    return value if isinstance(value, str) and _ASSEMBLY.fullmatch(value) and "." in value else None


def _ncbi_unit(accession, annotation):
    if not annotation:
        return f"assembly:{accession}"
    if not _TOKEN.fullmatch(annotation) or annotation.startswith("text:"):
        annotation = "text:" + annotation.encode().hex()
    return f"annotation:{accession}:{annotation}"


def _ncbi_selector(provider, distribution):
    kind, separator, value = distribution.partition(":")
    accession, annotation_separator, annotation = value.partition(":")
    prefix = ncbi.SOURCE[provider][0]
    if (
        not separator or not _ASSEMBLY.fullmatch(accession) or "." not in accession
        or not accession.startswith(prefix + "_")
        or (kind, bool(annotation_separator)) not in {("assembly", False), ("annotation", True)}
        or (kind == "annotation" and not _TOKEN.fullmatch(annotation))
    ):
        raise _selector_error()
    if annotation.startswith("text:"):
        try:
            annotation = bytes.fromhex(annotation[5:]).decode()
        except (ValueError, UnicodeError):
            raise _selector_error() from None
    if _ncbi_unit(accession, annotation) != distribution:
        raise _selector_error()
    return accession, annotation


def _ensembl_selector(distribution):
    fields = distribution.split(":")
    if (
        len(fields) == 4 and fields[0] == "numbered" and fields[1].isascii() and fields[1].isdecimal()
        and re.fullmatch(r"[A-Za-z0-9_]+", fields[2]) and _TOKEN.fullmatch(fields[3])
    ):
        _, release, species, assembly = fields
        return {"release": release, "species": species, "assembly": assembly}
    if (
        len(fields) == 5 and fields[0] == "integrated"
        and _RELEASE.fullmatch(fields[1]) and "-" in fields[1]
        and _ASSEMBLY.fullmatch(fields[2]) and "." in fields[2]
        and re.fullmatch(r"[a-z0-9_-]+", fields[3])
        and re.fullmatch(r"[0-9]{4}_(?:0[1-9]|1[0-2])", fields[4])
    ):
        _, release, assembly, provider, build = fields
        return {"release": release, "assembly": assembly, "annotation_provider": provider, "build": build}
    raise _selector_error()


def canonical_reference_request(request: Request, source: Source) -> Request:
    """Spell already resolved reference selectors in their portable canonical form.

    Callers can use this when explicitly pinning a reference selected by an alias.
    Replacing an evolving selector with a concrete one requires caller intent.
    """
    if request.provider != source.provider or source.provider not in REFERENCE_PROVIDERS:
        raise _selector_error()
    related_accessions = {source.accession, *(source.metadata.get(key) for key in (
        "assembly", "assembly_accession", "concept_accession",
    ))}
    assemblies = {source.metadata.get(key) for key in ("assembly", "assembly_accession")}
    releases = {source.metadata.get(key) for key in ("release", "version")}
    return replace(
        request,
        accession=(source.accession if request.accession not in related_accessions else request.accession),
        assembly=(source.metadata.get("assembly_accession") or source.metadata.get("assembly")
                  if request.assembly not in assemblies else request.assembly),
        release=(source.metadata.get("version") or source.metadata.get("release")
                 if request.release not in releases else request.release),
    )


@dataclass(frozen=True, slots=True)
class _Reference:
    distribution: Distribution
    row: dict


class _ReferenceProvider(BaseProvider):
    @abstractmethod
    def _rows(self, client, request):
        ...

    @abstractmethod
    def _identity(self, source):
        ...

    def _verify_url(self, url, *, runtime=False):
        try:
            if runtime:
                if not valid_transport_url(url):
                    raise ValidationError("Invalid transfer location")
            else:
                source_url(url)
        except ValidationError:
            raise _error(ErrorCode.PRIVACY_RESTRICTION, "Reference archive returned a non-public location") from None
        if urlsplit(url).scheme != "https" or urlsplit(url).hostname not in self.archive_hosts:
            raise _error(ErrorCode.PRIVACY_RESTRICTION, "Reference archive returned an unexpected location")
        return url

    def _checksum_map(self, client, row):
        value = row.get("checksum")
        if not value and row.get("checksum_url"):
            manifest = self._verify_url(row["checksum_url"])
            document = catalog_text(client, manifest)
            if document is not None:
                member = row.get("checksum_member", row["filename"])
                value = checksums(document, manifest, member=member).get(member)
                if value is None:
                    raise _error(ErrorCode.SOURCE_UNVERIFIED, "Reference file is absent from its checksum inventory")
        if value and not value.startswith("bsd:"):
            algorithm, checksum = value.split(":", 1)
            return {algorithm: checksum}
        # Ensembl BSD sums and blocks cannot provide byte-exact digest or size evidence.
        return {}

    @staticmethod
    def _bsd_checksum(value):
        if value and value.startswith("bsd:"):
            _, checksum, blocks = value.split(":")
            return BsdChecksum(int(checksum), int(blocks))
        return None

    def _coordinates(self, row):
        metadata = {
            key: str(value) for key, value in {
                "assembly": row.get("assembly_name", row["assembly"]),
                "assembly_accession": row.get("assembly_accession"),
                "concept_accession": row.get("concept_accession"),
                "file_format": row["format"],
                "organism": row.get("species"),
                "release": row.get("release"),
                "version": row.get("version"),
            }.items() if value
        }
        return row["accession"], row["unit"], row["relative_path"], metadata

    def _immutable_version(self, row):
        return True

    def _distribution(self, client, row):
        accession, unit, member, metadata = self._coordinates(row)
        digest_map = self._checksum_map(client, row)
        bsd = self._bsd_checksum(row.get("checksum"))
        source = Source(self.name, accession, unit, member, metadata=metadata, checksums=digest_map, bsd_checksum=bsd)
        suggested_path = member
        try:
            placement_path(suggested_path)
        except ValidationError:
            # A catalogue member may use a name reserved by project metadata.
            suggested_path = f"data/{self.name}/{member}"
            placement_path(suggested_path)
        return Distribution(
            source,
            DistributionEvidence(
                checksums=tuple(ChecksumEvidence(name, value, EvidenceBasis.CURRENT_UPSTREAM)
                                for name, value in sorted(digest_map.items())),
                immutable_version=self._immutable_version(row),
                current_version_confirmed=True,
                bsd_checksum=bsd,
            ),
            suggested_path=suggested_path,
        )

    def _resolve(self, request, *, policy):
        if request.runs or request.samples:
            raise _selector_error()
        # Reuse the existing operation-local catalogue view. A later call starts fresh.
        client = ensembl._FreshCatalogue(self.client)
        selected, warnings = self._rows(client, request)
        selected = [row for row in selected if member_matches(request, row["relative_path"])]
        records, diagnostics = self._resolved_rows(client, selected, request=request)
        members = tuple(record.distribution for record in records)
        counts = Counter(item.source.member for item in members)
        if duplicated := {member for member, count in counts.items() if count > 1}:
            # Duplicate member names cannot be used as a unique request member reference.
            # Allow callers to select other, distinct members from the same collection.
            diagnostics.append(Diagnostic(
                ErrorCode.SOURCE_AMBIGUOUS,
                "More than one reference distribution contains the same member. Select a distribution.",
                request_key=request.key,
            ))
            members = tuple(item for item in members if item.source.member not in duplicated)
        if warnings:
            requested_exact = self.name == "gencode" and request.members and (
                set(request.members) == {member.source.member for member in members}
            )
            diagnostics.append(Diagnostic(
                ErrorCode.SOURCE_UNVERIFIED, "The reference catalogue contains unsupported member paths",
                Severity.WARNING if requested_exact else Severity.ERROR, request_key=request.key,
            ))
        if any(item.severity is Severity.ERROR for item in diagnostics):
            status = ResolutionStatus.PARTIAL if members else ResolutionStatus.UNKNOWN
        elif not members:
            status = ResolutionStatus.UNAVAILABLE
            diagnostics.append(Diagnostic(ErrorCode.TARGET_NOT_FOUND,
                                          "No public reference distribution matches the selector", request_key=request.key))
        else:
            status = ResolutionStatus.COMPLETE
        return DistributionSet(request.key, status, members, tuple(diagnostics))

    def _resolved_rows(self, client, rows, *, request):
        records = {}
        conflicts = set()
        diagnostics = []
        for row in rows:
            try:
                distribution = self._distribution(client, row)
            except (OperationError, *ARCHIVE_METADATA_ERRORS) as error:
                diagnostic = archive_diagnostic(error, request=request)
                if diagnostic not in diagnostics:
                    diagnostics.append(diagnostic)
                continue
            source = distribution.source
            key = (source.accession, source.distribution, source.member)
            record = _Reference(distribution, row)
            if records.setdefault(key, record) != record:
                conflicts.add(key)
        if conflicts:
            diagnostics.append(Diagnostic(ErrorCode.SOURCE_AMBIGUOUS,
                                          "The reference catalogue disagrees about a concrete file", request_key=request.key))
        return tuple(records[key] for key in sorted(records.keys() - conflicts)), diagnostics

    def _find_location(self, client, source):
        try:
            identity = self._identity(source)
        except OperationError:
            raise _error(ErrorCode.INVALID_ARGUMENT, "Invalid concrete reference distribution") from None
        result = self.archive.locate(client, identity, source.member)
        if result is None:
            return None
        return self._verify_url(result.url, runtime=True), result.checksum

    def _inspect(self, source, *, policy):
        client = ensembl._FreshCatalogue(self.client)
        location = self._find_location(client, source)
        if location is None:
            return None
        request = self._request_for_source(source)
        chosen, _ = self._rows(client, request)
        members, diagnostics = self._resolved_rows(
            client, (row for row in chosen if row["relative_path"] == source.member), request=request,
        )
        if diagnostics:
            raise OperationError(replace(diagnostics[0], request_key=None))
        match = next((item.distribution for item in members if
                      (item.distribution.source.accession, item.distribution.source.member,
                       item.distribution.source.distribution) == (source.accession, source.member, source.distribution)), None)
        if match is None:
            raise _error(ErrorCode.SOURCE_UNVERIFIED, "The reference archive cannot corroborate its file location")
        url, located_checksum = location
        observed = dict(match.source.checksums)
        located_bsd = self._bsd_checksum(located_checksum)
        if located_bsd is not None and located_bsd != match.source.bsd_checksum:
            raise _error(ErrorCode.SOURCE_UNVERIFIED, "Reference archive BSD inventories disagree")
        if located_checksum and located_bsd is None:
            algorithm, checksum = located_checksum.split(":", 1)
            if algorithm in observed and observed[algorithm] != checksum:
                raise _error(ErrorCode.SOURCE_UNVERIFIED, "Reference archive checksum inventories disagree")
            observed[algorithm] = checksum
        head = self._head(url)
        if head:
            for algorithm, checksum in head.checksums:
                if algorithm in observed and observed[algorithm] != checksum:
                    raise _error(ErrorCode.SOURCE_UNVERIFIED, "Reference file metadata disagrees with its inventory")
                observed[algorithm] = checksum
        # The current Source is still a portable archive coordinate after a redirect.
        current = replace(match.source, checksums=observed)
        return replace(match, source=current, evidence=replace(
            match.evidence, size=head.size if head else None,
            checksums=tuple(ChecksumEvidence(name, value, EvidenceBasis.CURRENT_UPSTREAM)
                            for name, value in sorted(observed.items())),
        ))

    def _head(self, url):
        try:
            response = private_head(self.client, url, fresh=True)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (405, 501):
                return None
            raise
        self._verify_url(str(response.url), runtime=True)
        return read_head(response)

    def _locations(self, source, *, policy, public_only):
        location = self._find_location(ensembl._FreshCatalogue(self.client), source)
        if location is None:
            return ()
        return (TransportLocation(location[0]),)

    def _request_for_source(self, source):
        return Request("inspect", self.name, accession=source.accession, distribution=source.distribution,
                       members=(source.member,))

    def _search(self, query, *, policy):
        client = ensembl._FreshCatalogue(self.client)
        rows = self._search_rows(client, query)
        grouped = {}
        for row in rows:
            key = (row["accession"], row["unit"])
            description = f"{row.get('species') or self.name} — {row['unit']}"
            grouped[key] = SearchHit(self.name, key[0], description)
        if query.cursor is not None and not re.fullmatch(r"[0-9]{1,10}", query.cursor):
            raise _error(ErrorCode.INVALID_ARGUMENT, "Invalid reference search cursor")
        start = int(query.cursor or "0")
        hits = tuple(grouped[key] for key in sorted(grouped))
        end = start + query.limit
        return SearchResult(hits[start:end], str(end) if end < len(hits) else None)


class _NcbiProvider(_ReferenceProvider):
    archive = ncbi
    archive_hosts = frozenset({"ftp.ncbi.nlm.nih.gov"})

    def _spec(self, request):
        spec = {"provider": self.name}
        accession = request.accession
        assembly = request.assembly
        annotation = None
        if accession is not None and not _ASSEMBLY.fullmatch(accession.upper()):
            raise _selector_error()
        if request.distribution is not None:
            pinned_assembly, annotation = _ncbi_selector(self.name, request.distribution)
            if accession is not None and accession.upper() not in {pinned_assembly, pinned_assembly.split(".")[0]}:
                raise _selector_error()
            accession = pinned_assembly
        if accession or assembly:
            spec["assembly"] = accession.upper() if accession else assembly
        if request.release is not None:
            if _DATE.fullmatch(request.release):
                spec["release"] = request.release
            else:
                if not _compatible(annotation, request.release) and not (
                    annotation and annotation.endswith("-" + request.release)
                ):
                    raise _selector_error()
                annotation = annotation or request.release
        if annotation:
            spec["annotation"] = annotation
        return spec

    def _rows(self, client, request):
        warnings = []
        spec = self._spec(request)
        rows = self._catalogue(client, {**spec, "diagnostic": warnings.append})
        rows = [row for row in rows if (
            request.distribution in {None, row["unit"]}
            and (request.assembly is None or normalized(request.assembly) in row["assemblies"])
        )]
        # An unversioned accession follows the newest released assembly by default.
        if (request.accession and "." not in request.accession and request.release is None
                and request.distribution is None and rows):
            version = max(int(row["accession"].rsplit(".", 1)[1]) for row in rows)
            rows = [row for row in rows if int(row["accession"].rsplit(".", 1)[1]) == version]
        return rows, warnings

    def _catalogue(self, client, spec, query=None):
        rows = self.archive.search(client, spec, query)
        if not rows:
            return []
        reports = {}
        for report in ncbi._catalog(client, spec, query, ncbi.SOURCE[self.name][1]):
            if reports.setdefault(report["accession"], report) != report:
                raise _error(ErrorCode.SOURCE_AMBIGUOUS, "NCBI Datasets returned conflicting assembly records")
        for row in rows:
            accession = row["assembly"]
            info = reports[accession].get("assembly_info", {})
            assembly_name = info.get("assembly_name") or accession
            row.update(
                accession=accession,
                concept_accession=accession.split(".")[0],
                assembly_accession=accession,
                assembly_name=assembly_name,
                assemblies={normalized(value) for value in (accession, accession.split(".")[0],
                                                             assembly_name, info.get("synonym"))},
                version=row.get("annotation") or accession.rsplit(".", 1)[1],
                unit=_ncbi_unit(accession, row.get("annotation")),
            )
        return rows

    def _identity(self, source):
        accession, annotation = _ncbi_selector(self.name, source.distribution)
        if source.accession != accession:
            raise _selector_error()
        return {"provider": self.name, "assembly": accession, "annotation": annotation}

    def _search_rows(self, client, query):
        if query.distribution in _FORMATS:
            return self._catalogue(client, {"provider": self.name, "format": query.distribution}, query.query)
        if query.distribution is not None:
            accession, _ = _ncbi_selector(self.name, query.distribution)
            request = Request("search", self.name, accession=accession, distribution=query.distribution)
            selected, _ = self._rows(client, request)
            return [row for row in selected if normalized(query.query) in self._search_text(row)]
        return self._catalogue(client, {"provider": self.name}, query.query)

    @staticmethod
    def _search_text(row):
        return normalized(" ".join(str(row.get(key) or "") for key in (
            "accession", "assembly_name", "species", "taxon", "release", "version", "relative_path", "format",
        )))

    def _checksum_map(self, client, row):
        digest_map = super()._checksum_map(client, row)
        # The old catalogue keeps one checksum per member. Consult the same
        # inventories to retain every standardized checksum the archive publishes.
        member = row["relative_path"]
        root = self._verify_url(row["url"].removesuffix(quote(member)))
        names = {name for name, directory in ncbi._index(client, root) if not directory}
        for filename, algorithm in ncbi._CHECKSUM_FILES:
            if filename in names:
                url = root + filename
                document = catalog_text(client, url)
                digest = checksums(document, url, algorithm=algorithm, member=member).get(member) if document else None
                if digest:
                    digest_map[algorithm] = digest.split(":", 1)[1]
        return digest_map

    def _immutable_version(self, row):
        # Current annotation files in an assembly directory can be replaced
        # independently from the assembly accession's sequence version.
        return not row.get("annotation") or "/annotation_releases/" in urlsplit(row["url"]).path


class RefSeqProvider(_NcbiProvider):
    """Versioned NCBI RefSeq assemblies and archived annotation releases."""

    name = "ncbi_refseq"


class GenBankProvider(_NcbiProvider):
    """Versioned NCBI GenBank assemblies and their declared annotation files."""

    name = "ncbi_genbank"


class EnsemblProvider(_ReferenceProvider):
    """Numbered and integrated Ensembl releases with exact build coordinates."""

    name = "ensembl"
    archive = ensembl
    archive_hosts = frozenset({"ftp.ensembl.org", "ftp.ebi.ac.uk"})

    def _rows(self, client, request):
        warnings = []
        spec = {"diagnostic": warnings.append}
        if request.distribution is not None:
            spec.update(_ensembl_selector(request.distribution))
        if request.release is not None:
            if not _RELEASE.fullmatch(request.release) or not _compatible(spec.get("release"), request.release):
                raise _selector_error()
            spec["release"] = request.release
        if request.assembly is not None and "assembly" not in spec:
            spec["assembly"] = request.assembly
        if request.accession is not None and _ASSEMBLY.fullmatch(request.accession.upper()):
            spec.setdefault("assembly", request.accession.upper())
        elif request.accession is not None and "-" not in spec.get("release", "-"):
            if not re.fullmatch(r"[A-Za-z0-9_]+", request.accession):
                raise _selector_error()
            spec.setdefault("species", request.accession)
        elif request.accession is not None and request.distribution is None:
            # With an integrated release the index uses an assembly accession or name.
            spec.setdefault("assembly", request.accession)
        if request.members:
            spec["files"] = request.members
        rows = self._catalogue(client, spec)
        rows = [row for row in rows if (
            request.distribution in {None, row["unit"]}
            and (request.assembly is None or self._matches_assembly(row, request.assembly))
            and (request.accession is None or self._matches_accession(row, request.accession))
        )]
        return rows, warnings

    @staticmethod
    def _matches_assembly(row, value):
        return any(assembly_matches(value, item, "ensembl") for item in (
            row["assembly"], row.get("assembly_accession"),
        ) if item)

    @classmethod
    def _matches_accession(cls, row, value):
        return cls._matches_assembly(row, value) or normalized(value) in {normalized(item) for item in (
            row["accession"], row.get("concept_accession"),
        ) if item}

    def _catalogue(self, client, spec, query=None):
        rows = self.archive.search(client, spec, query)
        assemblies = {}
        for row in rows:
            release, species, assembly = row["release"], row["species"], row["assembly"]
            if release.isdecimal():
                if release not in assemblies:
                    assemblies[release] = {(name, label): _versioned_assembly(accession)
                                           for name, _, label, accession, _ in ensembl._archived_genomes(client, release)}
                accession = assemblies[release].get((species, assembly))
                row.update(assembly_accession=accession, accession=accession or species,
                           concept_accession=species, version=release)
            else:
                row.update(accession=row["assembly_accession"], version=row["build"])
        return rows

    def _identity(self, source):
        identity = _ensembl_selector(source.distribution)
        release = identity["release"]
        if release.isdecimal():
            if source.accession != identity["species"] and not _ASSEMBLY.fullmatch(source.accession):
                raise _selector_error()
        elif source.accession != identity["assembly"]:
            raise _selector_error()
        return identity

    def _find_location(self, client, source):
        identity = self._identity(source)
        release = identity["release"]
        if release.isdecimal() and not self._matches_numbered_accession(client, source, identity):
            return None
        return super()._find_location(client, source)

    @staticmethod
    def _matches_numbered_accession(client, source, identity):
        matching = {_versioned_assembly(accession) or species
                    for species, _, assembly, accession, _ in ensembl._archived_genomes(client, identity["release"])
                    if species == identity["species"] and assembly == identity["assembly"]}
        return matching == {source.accession}

    def numbered_inventory_checksum(self, source: Source, *, policy: ExecutionPolicy) -> BsdChecksum | None:
        """Look up BSD inventory evidence outside the standard cryptographic checksum fields."""
        self._check_provider(source.provider)
        self._check_network(policy)
        identity = self._identity(source)
        release = identity["release"]
        if not release.isdecimal():
            return None
        client = ensembl._FreshCatalogue(self.client)
        try:
            if not self._matches_numbered_accession(client, source, identity):
                return None
            for formats in ensembl.LEGACY_TYPES.values():
                for pattern in formats:
                    directory = pattern.format(species=identity["species"])
                    if not source.member.startswith(directory + "/"):
                        continue
                    member = source.member.removeprefix(directory + "/")
                    inventory = f"{ensembl.FTP}/release-{release}/{directory}/CHECKSUMS"
                    document = catalog_text(client, inventory)
                    if document is not None:
                        observed = checksums(document, inventory, bsd=True, member=member).get(member)
                        if observed is not None:
                            return self._bsd_checksum(observed)
        except ARCHIVE_METADATA_ERRORS as error:
            raise OperationError(archive_diagnostic(error)) from None
        return None

    def _search_rows(self, client, query):
        spec = {}
        if query.distribution in _FORMATS:
            spec["format"] = query.distribution
        elif query.distribution is not None:
            spec.update(_ensembl_selector(query.distribution))
        if _ASSEMBLY.fullmatch(query.query.upper()):
            spec.setdefault("assembly", query.query.upper())
        rows = self._catalogue(client, spec, query.query)
        if query.distribution not in _FORMATS and query.distribution is not None:
            return [row for row in rows if row["unit"] == query.distribution]
        return rows


class GencodeProvider(_ReferenceProvider):
    """Official human and mouse GENCODE release inventories."""

    name = "gencode"
    archive = gencode
    archive_hosts = frozenset({"ftp.ebi.ac.uk"})

    @staticmethod
    def _selector(distribution):
        fields = distribution.split(":")
        if len(fields) != 3 or fields[0] != "gencode" or fields[1] not in {"human", "mouse"}:
            raise _selector_error()
        organism, release = fields[1:]
        if _canonical_gencode(release) != release or (organism == "mouse") != release.startswith("M"):
            raise _selector_error()
        return {"species": organism, "release": release}

    @staticmethod
    def _assembly_releases(client, assembly):
        for organism, _, _ in gencode.SPECIES:
            history = gencode.ReleaseHistory()
            history.feed(client.get(f"https://www.gencodegenes.org/{organism}/releases.html").text)
            released = [row for row in history.rows if _GENCODE.fullmatch(row[1])]
            if not released:
                raise _error(ErrorCode.SOURCE_UNVERIFIED, "GENCODE release history returned no release records")
            for row in released:
                if normalized(assembly) in {normalized(row[4]), normalized(row[4].split(".p")[0])}:
                    yield {"species": organism, "release": row[1], "assembly": assembly}
                    break

    def _rows(self, client, request):
        warnings = []
        spec = {"diagnostic": warnings.append, "exact_members": request.members}
        if request.distribution is not None:
            spec.update(self._selector(request.distribution))
        for selector in (request.accession, request.release):
            if selector is not None:
                version = _canonical_gencode(selector)
                existing = spec.get("release", version)
                if existing.removesuffix(LIFT_SUFFIX) != version.removesuffix(LIFT_SUFFIX):
                    raise _selector_error()
                if request.distribution is not None and version.endswith(LIFT_SUFFIX) and existing != version:
                    raise _selector_error()
                spec["release"] = version if version.endswith(LIFT_SUFFIX) else existing
        if request.assembly is not None:
            spec["assembly"] = request.assembly

        release = spec.get("release")
        if release is None:
            if request.assembly is None:
                return self._catalogue(client, spec), warnings
            return [row for item in self._assembly_releases(client, request.assembly)
                    for row in self._catalogue(client, {**spec, **item})], warnings
        if release.endswith(LIFT_SUFFIX):
            return self._catalogue(client, spec), warnings
        rows = self._catalogue(client, spec)
        if request.distribution is None and not release.startswith("M") and (
            _grch37(request.assembly) or any(pattern.startswith(MAPPING) for pattern in (*request.members, *request.include))
        ):
            rows.extend(self._catalogue(client, {**spec, "release": release + LIFT_SUFFIX}))
        return rows, warnings

    def _catalogue(self, client, spec, query=None):
        release = spec.get("release", "")
        if release.endswith(LIFT_SUFFIX):
            if "assembly" in spec and not (_grch37(spec["assembly"]) or _versioned_assembly(spec["assembly"])):
                return []
            if spec.get("species", "human") != "human" or spec.get("taxon", "9606") != "9606":
                return []
            rows = mapped_gencode_rows(client, release.removesuffix(LIFT_SUFFIX))
            return [row for row in rows if (
                spec.get("format", row["format"]) == row["format"]
                and ("assembly" not in spec or spec["assembly"].casefold() in {
                    "grch37", "hg19", row["assembly"].casefold(), row.get("assembly_accession", "").casefold(),
                })
                and (not query or normalized(query) in normalized(" ".join(str(value) for value in row.values())))
            )]
        records = []
        for row in self.archive.search(client, spec, query):
            if row["relative_path"].startswith(MAPPING):
                # The native inventory can contain entries for a distinct assembly.
                continue
            row.update(accession=row["release"], version="v" + row["release"])
            records.append(row)
        return records

    def _identity(self, source):
        identity = self._selector(source.distribution)
        if (source.accession != identity["release"]
                or identity["release"].endswith(LIFT_SUFFIX) != source.member.startswith(MAPPING)):
            raise _selector_error()
        return identity

    def _find_location(self, client, source):
        identity = self._identity(source)
        if identity["release"].endswith(LIFT_SUFFIX):
            for row in self._catalogue(client, identity):
                if row["relative_path"] == source.member:
                    return self._verify_url(row["url"], runtime=True), row.get("checksum")
            return None
        return super()._find_location(client, source)

    def _search_rows(self, client, query):
        spec = {}
        if query.distribution in _FORMATS:
            spec["format"] = query.distribution
        elif query.distribution is not None:
            spec.update(self._selector(query.distribution))
        if re.fullmatch(r"(?:GRCh|GRCm)[0-9]+(?:\.p[0-9]+)?", query.query, re.IGNORECASE):
            if "release" not in spec:
                return [row for item in self._assembly_releases(client, query.query)
                        for row in self._catalogue(client, {**spec, **item})]
            spec["assembly"] = query.query
            return self._catalogue(client, spec)
        if query.query in {"9606", "10090"}:
            spec["taxon"] = query.query
        else:
            try:
                release = _canonical_gencode(query.query)
            except OperationError:
                pass
            else:
                fixed = spec.get("release", release)
                if fixed != release and (release.endswith(LIFT_SUFFIX) or fixed.removesuffix(LIFT_SUFFIX) != release):
                    return []
                return self._catalogue(client, {**spec, "release": fixed})
        return self._catalogue(client, spec, query.query)


def _grch37(value):
    return value is not None and bool(re.fullmatch(r"GRCh37(?:\.p[0-9]+)?|hg19", value, re.IGNORECASE))
