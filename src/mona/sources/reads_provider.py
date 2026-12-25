"""Common Provider implementation for INSDC read archives and GEO-linked reads."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field, fields, replace
from pathlib import PurePosixPath
from xml.etree import ElementTree

import httpx

from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError, Severity
from mona.contracts.sources import (
    ChecksumEvidence,
    Distribution,
    DistributionEvidence,
    DistributionSet,
    EvidenceBasis,
    ReadRole,
    RelationBasis,
    ResolutionStatus,
    SearchHit,
    SearchResult,
    TransportLocation,
)
from mona.core.canonical import ValidationError
from mona.core.errors import DataError
from mona.core.intent import Request
from mona.core.models import Source, portable_text
from mona.sources.archives import file_format
from mona.sources.archives.reads import ACCESSION, DISTRIBUTIONS, RUN

from . import reads_catalog as catalog
from .common import BaseProvider, member_matches, sample_matches
from .correspondence import LibraryLayout, SequencingReadRelation

_LOOKUP_ERRORS = (httpx.HTTPError, DataError, OperationError, ValueError)
_NCBI_NAMES = {"ncbi", "ncbi-sra", "ncbi_sra", "ncbi-reads", "ncbi_reads", "sra"}
_GEO_NAMES = {"geo", "geo-reads", "geo_reads"}
_ROLE_TOKEN = re.compile(r"[^a-z0-9]+")
_MATE_TOKEN = re.compile(r"(?:^|[._-])r([12])(?:[._-]|$)", re.IGNORECASE)
_TECHNICAL_TOKEN = re.compile(
    r"(?:^|[._-])(?:i[0-9]+|index[0-9]*|technical)(?:[._-]|$)", re.IGNORECASE
)
_ARCHIVE_ROLES = {
    "r1": ReadRole.R1,
    "read1": ReadRole.R1,
    "forward": ReadRole.R1,
    "r2": ReadRole.R2,
    "read2": ReadRole.R2,
    "reverse": ReadRole.R2,
    "single": ReadRole.SINGLE,
    "singleend": ReadRole.SINGLE,
    "unpaired": ReadRole.UNPAIRED,
    "orphan": ReadRole.UNPAIRED,
    "technical": ReadRole.TECHNICAL,
    "technicalread": ReadRole.TECHNICAL,
    "index": ReadRole.TECHNICAL,
    "index1": ReadRole.TECHNICAL,
    "index2": ReadRole.TECHNICAL,
    "read": ReadRole.READ,
    "applicationread": ReadRole.READ,
    "biological": ReadRole.READ,
}
_LAYOUT = {"SINGLE": LibraryLayout.SINGLE_END, "PAIRED": LibraryLayout.PAIRED_END}


@dataclass
class _Run:
    record: catalog.RunRecord
    ena: dict | None = None
    ncbi: ElementTree.Element | None = None
    geo_samples: set[str] = field(default_factory=set)
    geo_series: set[str] = field(default_factory=set)
    provisional_issues: tuple[catalog.Issue, ...] = ()


def _merge(dest: _Run, incoming: catalog.RunRecord) -> None:
    values = {}
    for entry in fields(incoming):
        name = entry.name
        before, after = getattr(dest.record, name), getattr(incoming, name)
        if before and after and before != after and name not in {"title", "layout"}:
            raise DataError("Conflicting archive accession metadata")
        if name == "layout" and before and after and before != after:
            values[name] = "UNKNOWN"
        else:
            values[name] = before or after
    dest.record = catalog.RunRecord(**values)


def _role(
    item: catalog.ArchiveFile,
    run: catalog.RunRecord,
    distribution: str,
    *,
    many_application_reads: bool,
) -> tuple[ReadRole, RelationBasis]:
    explicit = _ARCHIVE_ROLES.get(_ROLE_TOKEN.sub("", (item.role or "").casefold()))
    if explicit is not None:
        return explicit, RelationBasis.ARCHIVE_METADATA
    name = PurePosixPath(item.name).name
    if distribution.replace("-", "_") == "ena_fastq":
        # ENA assigns these names to archive-generated files based on read structure.
        normal = re.fullmatch(re.escape(run.run) + r"(?:_(\d+))?\.fastq\.gz", name)
        if normal is not None:
            if many_application_reads and normal[1] is not None:
                return ReadRole.READ, RelationBasis.ARCHIVE_METADATA
            if run.layout == "SINGLE" and normal[1] in {None, "1"}:
                return ReadRole.SINGLE, RelationBasis.ARCHIVE_METADATA
            if run.layout == "PAIRED":
                if normal[1] is None:
                    return ReadRole.UNPAIRED, RelationBasis.ARCHIVE_METADATA
                if normal[1] in {"1", "2"}:
                    return ReadRole(f"R{normal[1]}"), RelationBasis.ARCHIVE_METADATA
            if normal[1] not in {None, "1", "2"}:
                return ReadRole.READ, RelationBasis.ARCHIVE_METADATA
        if name in {run.run + "_consensus.fastq.gz", run.run + "_subreads.fastq.gz"}:
            return ReadRole.READ, RelationBasis.ARCHIVE_METADATA
    if distribution != "sra" and file_format(name) in {"fq", "fastq"}:
        if _TECHNICAL_TOKEN.search(name):
            return ReadRole.TECHNICAL, RelationBasis.FILENAME_INFERENCE
        if hint := _MATE_TOKEN.search(name):
            return ReadRole(f"R{hint[1]}"), RelationBasis.FILENAME_INFERENCE
        if run.layout != "SINGLE" and (
            hint := re.fullmatch(
                re.escape(run.run) + r"_([12])\.(?:fastq|fq)(?:\.gz)?", name
            )
        ):
            return ReadRole(f"R{hint[1]}"), RelationBasis.FILENAME_INFERENCE
    return ReadRole.UNKNOWN, RelationBasis.UNKNOWN


def _diagnostic(issue: catalog.Issue, request_key: str | None = None) -> Diagnostic:
    return Diagnostic(
        issue.code,
        issue.message,
        Severity.WARNING if not issue.informational else Severity.INFO,
        request_key=request_key,
        retryable=issue.retryable,
    )


def _distribution(requested: str | None) -> str | None:
    name = (requested or "ena_fastq").replace("-", "_")
    return name if name in DISTRIBUTIONS else None


def _sample_membership(requested: tuple[str, ...], run: _Run) -> bool | None:
    """Return unknown when an absent field could conceal a selected sample."""
    identifiers = {run.record.archive_sample, run.record.biosample} | run.geo_samples
    if sample_matches(requested, identifiers):
        return True
    for namespace in (catalog.ARCHIVE_SAMPLE, catalog.BIOSAMPLE, catalog.SAMPLE):
        expected = {sample for sample in requested if namespace.fullmatch(sample)}
        known = {
            sample for sample in identifiers if sample and namespace.fullmatch(sample)
        }
        if expected and known and expected.isdisjoint(known):
            return False
    return None


def _origin_metadata(
    run: _Run,
    request: Request | None,
    role: ReadRole,
    basis: RelationBasis,
    member: str,
) -> dict[str, str]:
    record = run.record
    project = (
        record.study
        if request and request.accession == record.study
        else record.bioproject or record.study
    )
    series = (
        request.accession if request and request.accession in run.geo_series else None
    )
    if series is None and len(run.geo_series) == 1:
        (series,) = run.geo_series
    samples = run.geo_samples
    if request and request.samples:
        declared = {
            sample for sample in request.samples if catalog.SAMPLE.fullmatch(sample)
        }
        if declared:
            samples = samples & declared
    sample = next(iter(samples)) if len(samples) == 1 else None
    title = None
    if record.title:
        try:
            title = portable_text(record.title)
        except ValidationError:
            pass
    metadata = {
        "title": title,
        "archive_sample": record.archive_sample,
        "biosample": record.biosample,
        "experiment": record.experiment,
        "run": record.run,
        "bioproject": project,
        "geo_series": series,
        "geo_sample": sample,
        "read_role": role.value,
        "read_role_basis": {
            RelationBasis.ARCHIVE_METADATA: "archive",
            RelationBasis.FILENAME_INFERENCE: "filename",
            RelationBasis.UNKNOWN: "unknown",
        }[basis],
        "file_format": file_format(member),
    }
    return {key: value for key, value in metadata.items() if value is not None}


def _pair(
    item: catalog.ArchiveFile,
    provider: str,
    run: str,
    distribution: str,
    role: ReadRole,
    basis: RelationBasis,
    *,
    many_application_reads: bool,
) -> tuple[str | None, RelationBasis | None]:
    if role not in {ReadRole.R1, ReadRole.R2}:
        return None, None
    coord = f"{provider}:{run}:{distribution}"
    name = PurePosixPath(item.name).name
    if (
        distribution.replace("-", "_") == "ena_fastq"
        and not many_application_reads
        and name == f"{run}_{role.value[-1]}.fastq.gz"
        and basis is RelationBasis.ARCHIVE_METADATA
    ):
        return coord, RelationBasis.ARCHIVE_METADATA
    match = _MATE_TOKEN.search(item.name)
    if match and match[1] == role.value[-1]:
        shared_name = item.name[: match.start(1)] + "*" + item.name[match.end(1) :]
        return f"{coord}:{shared_name}", RelationBasis.FILENAME_INFERENCE
    if re.fullmatch(
        re.escape(run) + rf"_{role.value[-1]}\.(?:fastq|fq)(?:\.gz)?", name
    ):
        shared_name = re.sub(r"_([12])\.", "_*.", item.name)
        return f"{coord}:{shared_name}", RelationBasis.FILENAME_INFERENCE
    return None, None


def _many_application_reads(
    inventory: catalog.Inventory, run: str, distribution: str
) -> bool:
    if distribution.replace("-", "_") != "ena_fastq":
        return False
    return any(
        (
            match := re.fullmatch(
                re.escape(run) + r"_([0-9]+)\.fastq\.gz", PurePosixPath(item.name).name
            )
        )
        and int(match[1]) > 2
        for item in inventory.files
    )


def _make_distribution(
    provider: str,
    distribution: str,
    run: _Run,
    item: catalog.ArchiveFile,
    request: Request | None = None,
    previous: Source | None = None,
    *,
    many_application_reads: bool = False,
) -> Distribution:
    role, basis = _role(
        item, run.record, distribution, many_application_reads=many_application_reads
    )
    pair_key, pair_basis = _pair(
        item,
        provider,
        run.record.run,
        distribution,
        role,
        basis,
        many_application_reads=many_application_reads,
    )
    library_layout = _LAYOUT.get(run.record.layout, LibraryLayout.UNKNOWN)
    metadata = _origin_metadata(run, request, role, basis, item.name)
    metadata["library_layout"] = library_layout.value
    if pair_key is not None and pair_basis is not None:
        metadata["pair_key"] = pair_key
        metadata["pair_basis"] = {
            RelationBasis.ARCHIVE_METADATA: "archive",
            RelationBasis.FILENAME_INFERENCE: "filename",
        }.get(pair_basis, "unknown")
    # Previous GEO links came from a different catalogue. Only preserve a
    # previous study identifier if the exact-run record lists it again.
    if previous is not None:
        project = previous.metadata.get("bioproject")
        if project is not None and project in {run.record.study, run.record.bioproject}:
            metadata["bioproject"] = project
    source = Source(
        provider,
        run.record.run,
        distribution,
        item.name,
        metadata=metadata,
        checksums=item.checksums,
        geo_samples=tuple(sorted(run.geo_samples)),
        geo_series_accessions=tuple(sorted(run.geo_series)),
    )
    return Distribution(
        source,
        DistributionEvidence(
            item.size,
            tuple(
                ChecksumEvidence(name, value, EvidenceBasis.CURRENT_UPSTREAM)
                for name, value in sorted(item.checksums.items())
            ),
        ),
        occurrence_key=f"{provider}:{run.record.run}:{distribution}:{item.name}",
        reads=SequencingReadRelation(
            geo_series=metadata.get("geo_series"),
            geo_sample=metadata.get("geo_sample"),
            archive_sample=run.record.archive_sample or run.record.biosample,
            experiment=run.record.experiment,
            run=run.record.run,
            role=role,
            pair_key=pair_key,
            pair_basis=pair_basis,
            basis=basis,
            library_layout=library_layout,
            geo_samples=tuple(sorted(run.geo_samples)),
            geo_series_accessions=tuple(sorted(run.geo_series)),
        ),
    )


class ReadsProvider(BaseProvider):
    """Read archive metadata without transferring datasets or assigning workspace paths."""

    def __init__(self, name: str, client=None) -> None:
        super().__init__(client)
        self._name = name

    @property
    def name(self) -> str:
        return self._name

    def _targets(
        self, request: Request
    ) -> tuple[tuple[catalog.GeoTarget, ...], tuple[catalog.Issue, ...]]:
        accession = request.accession
        if accession is None or not ACCESSION.fullmatch(accession):
            raise OperationError(
                Diagnostic(
                    ErrorCode.INVALID_ARGUMENT,
                    "The read selector requires a supported archive accession",
                    request_key=request.key,
                )
            )
        is_geo = bool(
            catalog.SERIES.fullmatch(accession) or catalog.SAMPLE.fullmatch(accession)
        )
        if self.name in _GEO_NAMES and not is_geo:
            raise OperationError(
                Diagnostic(
                    ErrorCode.INVALID_ARGUMENT,
                    "GEO-linked reads require a GSE or GSM accession",
                    request_key=request.key,
                )
            )
        if not is_geo:
            return (catalog.GeoTarget(accession),), ()
        samples = frozenset(
            sample for sample in request.samples if catalog.SAMPLE.fullmatch(sample)
        )
        if catalog.SAMPLE.fullmatch(accession) and samples and accession not in samples:
            return (), ()
        return catalog.geo_targets(self.client, accession, wanted_samples=samples)

    def _records(
        self, request: Request, distribution: str
    ) -> tuple[dict[str, _Run], list[catalog.Issue]]:
        targets, target_issues = self._targets(request)
        issues = list(target_issues)
        records: dict[str, _Run] = {}
        conflicts: set[str] = set()
        for target in targets:
            if (
                RUN.fullmatch(target.accession)
                and request.runs
                and target.accession not in request.runs
            ):
                continue
            ena = {}
            found = False
            issue_position = len(issues)
            try:
                ena = catalog.ena_report(
                    self.client,
                    target.accession,
                    distribution,
                    fresh=True,
                    issues=issues,
                )
            except _LOOKUP_ERRORS as exc:
                issues.append(catalog.failure(exc, target.accession))
            archive_entries: list[
                tuple[str, catalog.RunRecord, dict | ElementTree.Element]
            ] = [("ena", row, payload) for row, payload in ena.values()]
            if self.name in _NCBI_NAMES or (not ena and distribution != "ena_fastq"):
                try:
                    archive_entries.extend(
                        ("ncbi", row, payload)
                        for row, payload in catalog.ncbi_report(
                            self.client, target.accession, fresh=True
                        )
                    )
                except _LOOKUP_ERRORS as exc:
                    issue = catalog.failure(exc, target.accession)
                    if not ena or issue.uncertain:
                        issues.append(issue)
            for archive_name, row, payload in archive_entries:
                found = True
                if row.run in conflicts:
                    continue
                try:
                    run = records.setdefault(row.run, _Run(row))
                    _merge(run, row)
                    old = getattr(run, archive_name)
                    if old is not None:
                        if archive_name == "ncbi":
                            mismatch = ElementTree.tostring(
                                old
                            ) != ElementTree.tostring(payload)
                        else:
                            prefix = DISTRIBUTIONS[distribution]
                            mismatch = {
                                key: value
                                for key, value in old.items()
                                if key.startswith(prefix + "_")
                            } != {
                                key: value
                                for key, value in payload.items()
                                if key.startswith(prefix + "_")
                            }
                        if mismatch:
                            raise DataError("Conflicting archive file metadata")
                    setattr(run, archive_name, payload)
                    run.geo_samples.update(target.samples)
                    run.geo_series.update(target.series)
                    if request.accession and catalog.SERIES.fullmatch(
                        request.accession
                    ):
                        run.geo_series.add(request.accession)
                except DataError as exc:
                    del records[row.run]
                    conflicts.add(row.run)
                    issues.append(catalog.failure(exc, row.run, run=row.run))
            if not found and distribution == "sra" and RUN.fullmatch(target.accession):
                # SDL can publish a known Run before the catalogue mirrors include it.
                run = records.setdefault(
                    target.accession, _Run(catalog.RunRecord(target.accession))
                )
                run.provisional_issues += tuple(issues[issue_position:])
                del issues[issue_position:]
                run.geo_samples.update(target.samples)
                run.geo_series.update(target.series)
                if request.accession and catalog.SERIES.fullmatch(request.accession):
                    run.geo_series.add(request.accession)
            elif not found and not issues[issue_position:]:
                issues.append(
                    catalog.Issue(
                        ErrorCode.TARGET_NOT_FOUND,
                        f"No public Run records for {target.accession}",
                        run=target.accession
                        if RUN.fullmatch(target.accession)
                        else None,
                    )
                )
        return records, issues

    def _native_inventory(
        self, provider: str, run: _Run, distribution: str
    ) -> catalog.Inventory:
        if provider == "ena":
            return (
                catalog.ena_inventory(run.ena, distribution)
                if run.ena is not None
                else catalog.Inventory()
            )
        if distribution == "sra":
            return catalog.ncbi_normalized(self.client, run.record.run, fresh=True)
        if distribution != "submitted":
            return catalog.Inventory()
        if run.ncbi is None:
            records = tuple(
                catalog.ncbi_report(self.client, run.record.run, fresh=True)
            )
            if not records:
                return catalog.Inventory()
            if len(records) != 1:
                raise DataError("Multiple NCBI records for the same run")
            record, run.ncbi = records[0]
            _merge(run, record)
        return catalog.ncbi_originals(self.client, run.record.run, run.ncbi, fresh=True)

    def _files(self, run: _Run, distribution: str) -> tuple[str, catalog.Inventory]:
        archives = (
            ("ena",)
            if distribution == "ena_fastq"
            else (("ncbi", "ena") if self.name in _NCBI_NAMES else ("ena", "ncbi"))
        )
        issues: list[catalog.Issue] = []
        for provider in archives:
            try:
                inventory = self._native_inventory(provider, run, distribution)
            except _LOOKUP_ERRORS as exc:
                issues.append(catalog.failure(exc, run.record.run, run=run.record.run))
                continue
            if inventory.files:
                return provider, catalog.Inventory(inventory.files, inventory.issues)
            issues.extend(inventory.issues)
        return archives[0], catalog.Inventory(issues=tuple(issues))

    def _resolve(self, request, *, policy):
        distribution = _distribution(request.distribution)
        if (
            distribution is None
            or request.release is not None
            or request.assembly is not None
        ):
            return DistributionSet(
                request.key,
                ResolutionStatus.UNAVAILABLE,
                (),
                (
                    Diagnostic(
                        ErrorCode.INVALID_ARGUMENT,
                        "Unsupported distribution, release or assembly for sequencing reads",
                        request_key=request.key,
                    ),
                ),
            )
        try:
            records, issues = self._records(request, distribution)
        except OperationError as exc:
            return DistributionSet(
                request.key, ResolutionStatus.UNAVAILABLE, (), (exc.diagnostic,)
            )
        distributions = []
        for accession, run in sorted(records.items()):
            if request.runs and accession not in request.runs:
                continue
            membership = _sample_membership(request.samples, run)
            if membership is None:
                issues.append(
                    catalog.Issue(
                        ErrorCode.SOURCE_UNVERIFIED,
                        f"Missing selected Sample metadata for {accession}",
                        uncertain=True,
                        run=accession,
                    )
                )
            if not membership:
                continue
            provider, inventory = self._files(run, distribution)
            relevant = tuple(
                issue
                for issue in inventory.issues
                if (issue.member is None or member_matches(request, issue.member))
            )
            issues.extend(relevant)
            if not inventory.files:
                issues.extend(run.provisional_issues)
            if not inventory.files and not relevant and not request.members:
                issues.append(
                    catalog.Issue(
                        ErrorCode.SOURCE_UNAVAILABLE,
                        f"No public {distribution} distribution for {accession}",
                        run=accession,
                    )
                )
            if (
                len(run.geo_samples) > 1
                and len(run.geo_samples.intersection(request.samples)) != 1
            ):
                issues.append(
                    catalog.Issue(
                        ErrorCode.SOURCE_AMBIGUOUS,
                        f"Multiple GEO Samples link to {accession}",
                        run=accession,
                        uncertain=True,
                    )
                )
            many_application_reads = _many_application_reads(
                inventory, accession, distribution
            )
            distributions.extend(
                _make_distribution(
                    provider,
                    distribution,
                    run,
                    item,
                    request,
                    many_application_reads=many_application_reads,
                )
                for item in inventory.files
                if member_matches(request, item.name)
            )
        # Multiple runs may reuse the submitter's filename. Distinguish those
        # members without changing their archive coordinates or installing files.
        counts = Counter(item.source.member for item in distributions)
        paths = {
            item.occurrence_key: f"{item.source.accession}/{item.source.member}"
            if counts[item.source.member] > 1
            else item.source.member
            for item in distributions
        }
        if len(set(paths.values())) != len(paths):
            paths = {
                item.occurrence_key: f"{item.source.accession}/{item.source.member}"
                for item in distributions
            }
        distributions = [
            replace(item, suggested_path=paths[item.occurrence_key])
            for item in distributions
        ]
        relevant_issues = [
            issue
            for issue in issues
            if (not request.runs or issue.run is None or issue.run in request.runs)
            and (
                not request.samples
                or not issue.geo_samples
                or any(sample in issue.geo_samples for sample in request.samples)
                or not any(
                    catalog.SAMPLE.fullmatch(sample) for sample in request.samples
                )
            )
        ]
        incomplete = [issue for issue in relevant_issues if not issue.informational]
        if distributions:
            status = (
                ResolutionStatus.PARTIAL if incomplete else ResolutionStatus.COMPLETE
            )
        elif any(issue.uncertain for issue in incomplete):
            status = ResolutionStatus.UNKNOWN
        else:
            status = ResolutionStatus.UNAVAILABLE
            if not incomplete:
                relevant_issues.append(
                    catalog.Issue(
                        ErrorCode.TARGET_NOT_FOUND,
                        "The read selector matched no public distribution members",
                    )
                )
        return DistributionSet(
            request.key,
            status,
            tuple(distributions),
            tuple(
                dict.fromkeys(
                    _diagnostic(issue, request.key) for issue in relevant_issues
                )
            ),
        )

    def _search(self, query, *, policy):
        if query.cursor is not None and not re.fullmatch(r"[0-9]{1,12}", query.cursor):
            return SearchResult(
                (),
                diagnostics=(
                    Diagnostic(
                        ErrorCode.INVALID_ARGUMENT, "Invalid read search cursor"
                    ),
                ),
            )
        try:
            request = Request(
                "search",
                self.name,
                accession=query.query.strip().upper(),
                distribution=query.distribution,
            )
        except ValidationError:
            return SearchResult(
                (),
                diagnostics=(
                    Diagnostic(
                        ErrorCode.INVALID_ARGUMENT, "Invalid read search accession"
                    ),
                ),
            )
        result = self.resolve(request, policy=policy)
        inventory = {
            (item.source.provider, item.source.accession): item
            for item in result.distributions
        }
        hits = tuple(
            SearchHit(
                provider,
                run,
                item.source.metadata.get("title") or item.source.distribution,
            )
            for (provider, run), item in sorted(inventory.items())
        )
        start = int(query.cursor or 0)
        end = start + query.limit
        return SearchResult(
            hits[start:end], str(end) if end < len(hits) else None, result.diagnostics
        )

    def _concrete(
        self, source: Source, *, include_metadata: bool = False
    ) -> tuple[_Run, catalog.ArchiveFile, bool] | None:
        if (
            source.provider not in {"ena", *_NCBI_NAMES}
            or not RUN.fullmatch(source.accession or "")
            or _distribution(source.distribution) is None
            or source.member is None
        ):
            raise OperationError(
                Diagnostic(
                    ErrorCode.INVALID_ARGUMENT,
                    "Invalid concrete read archive coordinates",
                )
            )
        provider = "ena" if source.provider == "ena" else "ncbi"
        accession = source.accession
        distribution = _distribution(source.distribution)
        run = _Run(catalog.RunRecord(accession))
        try:
            if provider == "ena":
                report = catalog.ena_report(
                    self.client, accession, distribution, fresh=True
                )
                if accession in report:
                    run.record, run.ena = report[accession]
            elif include_metadata and distribution == "sra":
                try:
                    records = tuple(
                        catalog.ncbi_report(self.client, accession, fresh=True)
                    )
                except _LOOKUP_ERRORS:
                    records = ()
                if len(records) == 1:
                    run.record, run.ncbi = records[0]
            inventory = self._native_inventory(provider, run, distribution)
        except _LOOKUP_ERRORS as exc:
            issue = catalog.failure(exc, accession)
            if issue.code == ErrorCode.TARGET_NOT_FOUND:
                return None
            raise OperationError(_diagnostic(issue)) from None
        for item in inventory.files:
            if item.name == source.member:
                return (
                    run,
                    item,
                    _many_application_reads(inventory, accession, distribution),
                )
        for issue in inventory.issues:
            if issue.member in {None, source.member} and (
                issue.uncertain or issue.code is ErrorCode.PRIVACY_RESTRICTION
            ):
                raise OperationError(_diagnostic(issue))
        return None

    def _inspect(self, source, *, policy):
        selected = self._concrete(source, include_metadata=True)
        if selected is None:
            return None
        run, item, many = selected
        return _make_distribution(
            source.provider,
            source.distribution,
            run,
            item,
            previous=source,
            many_application_reads=many,
        )

    def _locations(self, source, *, policy, public_only):
        selected = self._concrete(source)
        if selected is None:
            return ()
        _, item, _ = selected
        return (TransportLocation(item.url),)
