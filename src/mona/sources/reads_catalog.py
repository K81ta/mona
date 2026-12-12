"""Archive metadata readers for the sequencing provider."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from itertools import islice
from urllib.parse import urlsplit
from xml.etree import ElementTree

import httpx

from mona.contracts.diagnostics import ErrorCode, OperationError
from mona.core.errors import DataError
from mona.sources.archives import private_get, private_head, safe_relative
from mona.sources.archives import reads as archive
from mona.sources.archives.reads import RUN

from .metadata import valid_transport_url

EXPERIMENT = archive.EXPERIMENT
ARCHIVE_SAMPLE = re.compile(r"[SED]RS[0-9]+")
BIOSAMPLE = re.compile(r"SAM(?:N|EA|D)[0-9]+")
STUDY = re.compile(r"[SED]RP[0-9]+")
PROJECT = re.compile(r"PRJ(?:NA|EB|DB)[0-9]+")
SAMPLE = re.compile(r"GSM[0-9]+")
SERIES = re.compile(r"GSE[0-9]+")
ESEARCH = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
_LINK = re.compile(r"\b(?:[SED]R[PRX]|PRJ(?:NA|EB|DB))[0-9]+\b")
_ACCESSIONS = {
    "archive_sample": ARCHIVE_SAMPLE,
    "biosample": BIOSAMPLE,
    "experiment": EXPERIMENT,
    "study": STUDY,
    "bioproject": PROJECT,
}
_ENA_FIELDS = (
    "run_accession",
    "experiment_accession",
    "sample_accession",
    "secondary_sample_accession",
    "study_accession",
    "secondary_study_accession",
    "library_layout",
    "experiment_title",
)
_UNAVAILABLE = {404, 410}
_RESTRICTED = {401, 403, 451}


@dataclass(frozen=True)
class Issue:
    code: ErrorCode
    message: str
    uncertain: bool = False
    retryable: bool = False
    member: str | None = None
    run: str | None = None
    geo_samples: frozenset[str] = frozenset()
    informational: bool = False


def failure(exc: Exception, subject: str, *, run: str | None = None) -> Issue:
    """Classify service failures with diagnostics that never include URLs."""
    if isinstance(exc, OperationError):
        return Issue(
            exc.diagnostic.code,
            f"Public archive metadata is inaccessible for {subject}",
            uncertain=exc.diagnostic.code is not ErrorCode.PRIVACY_RESTRICTION,
            retryable=bool(exc.diagnostic.retryable),
            run=run,
        )
    status = (
        exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
    )
    if status in _UNAVAILABLE:
        return Issue(
            ErrorCode.TARGET_NOT_FOUND,
            f"No public archive record for {subject}",
            run=run,
        )
    if status in _RESTRICTED:
        return Issue(
            ErrorCode.PRIVACY_RESTRICTION,
            f"Public archive access is restricted for {subject}",
            run=run,
        )
    retry = (
        status is not None
        and (status >= 500 or status in {408, 429})
        or isinstance(exc, httpx.RequestError)
    )
    return Issue(
        ErrorCode.SOURCE_UNVERIFIED,
        f"Archive metadata could not be verified for {subject}",
        uncertain=True,
        retryable=retry,
        run=run,
    )


def _match(pattern: re.Pattern[str], *values: object) -> str | None:
    return next(
        (
            value
            for value in values
            if isinstance(value, str) and pattern.fullmatch(value)
        ),
        None,
    )


@dataclass(frozen=True)
class RunRecord:
    run: str
    experiment: str | None = None
    archive_sample: str | None = None
    biosample: str | None = None
    study: str | None = None
    bioproject: str | None = None
    layout: str | None = None
    title: str | None = None

    @property
    def accessions(self) -> frozenset[str]:
        return frozenset(
            value
            for value in (
                self.run,
                self.experiment,
                self.archive_sample,
                self.biosample,
                self.study,
                self.bioproject,
            )
            if value is not None
        )


def _path_and_checksum(entry: dict) -> dict:
    if (digest := entry.get("checksum")) is None:
        return {}
    algorithm, _, checksum = digest.partition(":")
    return {algorithm: checksum}


@dataclass(frozen=True)
class ArchiveFile:
    name: str
    url: str
    size: int | None
    checksums: dict[str, str]
    role: str | None = None


@dataclass(frozen=True)
class Inventory:
    files: tuple[ArchiveFile, ...] = ()
    issues: tuple[Issue, ...] = ()


def _inventory(
    entries: Iterable[ArchiveFile], issues: Iterable[Issue], run: str, distribution: str
) -> Inventory:
    inventory: dict[str, ArchiveFile] = {}
    conflicts: set[str] = set()
    for item in entries:
        if inventory.setdefault(item.name, item) != item:
            conflicts.add(item.name)
    diagnostics = list(issues)
    for name in sorted(conflicts):
        del inventory[name]
        diagnostics.append(
            Issue(
                ErrorCode.SOURCE_AMBIGUOUS,
                f"Conflicting {distribution} catalogue members for {run}",
                uncertain=True,
                member=name,
                run=run,
            )
        )
    return Inventory(
        tuple(inventory[name] for name in sorted(inventory)), tuple(diagnostics)
    )


def _ena_record(row: dict, target: str) -> RunRecord:
    if (
        not isinstance(row, dict)
        or (run := _match(RUN, row.get("run_accession"))) is None
    ):
        raise DataError("Invalid ENA run accession")
    sample = (row.get("sample_accession"), row.get("secondary_sample_accession"))
    study = (row.get("study_accession"), row.get("secondary_study_accession"))
    layout = row.get("library_layout")
    title = row.get("experiment_title")
    record = RunRecord(
        run,
        experiment=_match(EXPERIMENT, row.get("experiment_accession")),
        archive_sample=_match(ARCHIVE_SAMPLE, *sample),
        biosample=_match(BIOSAMPLE, *sample),
        study=_match(STUDY, *study),
        bioproject=_match(PROJECT, *study),
        layout=layout.upper() if isinstance(layout, str) else None,
        title=title if isinstance(title, str) else None,
    )
    # A file report query itself is archive evidence when an older report omits
    # accession columns. Populated fields that contradict the query cannot qualify.
    for field, pattern in {"run": RUN, **_ACCESSIONS}.items():
        if not pattern.fullmatch(target):
            continue
        current = getattr(record, field)
        if current is not None and current != target:
            raise DataError("ENA run does not belong to the requested accession")
        return replace(record, **{field: target}) if current is None else record
    return record


def ena_report(
    client,
    target: str,
    distribution: str,
    *,
    fresh: bool = False,
    issues: list[Issue] | None = None,
) -> dict[str, tuple[RunRecord, dict]]:
    prefix = archive.DISTRIBUTIONS[distribution]
    basic = (*_ENA_FIELDS[:3], *(f"{prefix}_{key}" for key in ("ftp", "md5", "bytes")))
    metadata = (*basic, *_ENA_FIELDS[3:])
    extended = (*metadata, f"{prefix}_file_role")
    params = {"accession": target, "result": "read_run", "format": "json", "limit": 0}
    for fields in (extended, metadata, basic):
        try:
            response = private_get(
                client, archive.ENA, params | {"fields": ",".join(fields)}, fresh=fresh
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 400 or fields is basic:
                raise
            continue
        break
    raw = archive._json(response, "ENA")
    if not isinstance(raw, list):
        raise DataError("Invalid ENA run list")
    rows: dict[str, tuple[RunRecord, dict]] = {}
    conflicts: set[str] = set()
    for row in raw:
        try:
            record = _ena_record(row, target)
            if record.run in conflicts:
                continue
            if rows.setdefault(record.run, (record, row)) != (record, row):
                del rows[record.run]
                conflicts.add(record.run)
                raise DataError("Conflicting ENA records for the same run")
        except DataError as exc:
            if issues is None:
                raise
            run = (
                _match(RUN, row.get("run_accession")) if isinstance(row, dict) else None
            )
            issues.append(failure(exc, run or target, run=run))
    return rows


def _slots(value: object, count: int) -> list[str]:
    if value is None or value == "":
        return [""] * count
    if type(value) is int:
        value = str(value)
    if not isinstance(value, str) or len(slots := value.split(";")) != count:
        raise DataError("ENA file columns have different numbers of members")
    return slots


def ena_inventory(row: dict, distribution: str) -> Inventory:
    prefix = archive.DISTRIBUTIONS[distribution]
    run = row["run_accession"]
    ftp = row.get(f"{prefix}_ftp") or ""
    if not isinstance(ftp, str):
        raise DataError("Invalid ENA file list")
    if not ftp:
        if any(row.get(f"{prefix}_{column}") for column in ("bytes", "md5")):
            raise DataError("ENA returned file metadata without file locations")
        return Inventory()
    urls = ftp.split(";")
    md5 = _slots(row.get(f"{prefix}_md5"), len(urls))
    sizes = _slots(row.get(f"{prefix}_bytes"), len(urls))
    try:
        roles = _slots(row.get(f"{prefix}_file_role"), len(urls))
    except DataError:
        # An aggregated role cannot be assigned to the individual members.
        roles = [""] * len(urls)
    files = []
    issues = []
    for url, checksum, size, role in zip(urls, md5, sizes, roles, strict=True):
        name = None
        try:
            link = archive._https(url)
            name = safe_relative(archive._ena_member(run, link))
            if not valid_transport_url(link):
                raise DataError("Invalid ENA transport locator")
            entries = archive._ena_files(
                {
                    "run_accession": run,
                    f"{prefix}_ftp": url,
                    f"{prefix}_md5": checksum,
                    f"{prefix}_bytes": size,
                },
                distribution,
            )
            if not entries:
                issues.append(
                    Issue(
                        ErrorCode.SOURCE_UNAVAILABLE,
                        f"No public {distribution} location for a member of {run}",
                        member=name,
                        run=run,
                    )
                )
                continue
            (entry,) = entries
        except (DataError, ValueError):
            issues.append(
                Issue(
                    ErrorCode.SOURCE_UNVERIFIED,
                    f"Invalid {distribution} metadata for a member of {run}",
                    uncertain=True,
                    member=name,
                    run=run,
                )
            )
            continue
        files.append(
            ArchiveFile(
                name,
                entry["transfer_url"],
                entry.get("size_bytes"),
                _path_and_checksum(entry),
                role,
            )
        )
    return _inventory(files, issues, run, distribution)


def _external(
    record: ElementTree.Element | None, pattern: re.Pattern[str]
) -> str | None:
    if record is None:
        return None
    return _match(
        pattern,
        record.get("accession"),
        *(node.text for node in record.findall("IDENTIFIERS/*")),
    )


def _xml(client, url: str, params: dict, *, fresh: bool = False) -> ElementTree.Element:
    response = private_get(client, url, params, fresh=fresh)
    try:
        root = ElementTree.fromstring(response.content)
    except ElementTree.ParseError as exc:
        raise DataError("Invalid NCBI SRA XML") from exc
    if root.find(".//ERROR") is not None or root.tag == "ERROR":
        raise DataError("NCBI rejected an SRA record request")
    return root


def _entrez_uids(client, target: str) -> Iterator[str]:
    start = 0
    total = None
    seen = set()
    while total is None or start < total:
        root = _xml(
            client,
            ESEARCH,
            {
                "db": "sra",
                "term": target,
                "retstart": start,
                "retmax": 200,
                "retmode": "xml",
            },
            fresh=True,
        )
        count = root.findtext("Count", "")
        ids = [node.text or "" for node in root.findall("IdList/Id")]
        if (
            root.tag != "eSearchResult"
            or not re.fullmatch(r"[0-9]+", count)
            or any(not re.fullmatch(r"[0-9]+", uid) for uid in ids)
            or (total is not None and total != int(count))
            or seen.intersection(ids)
            or len(set(ids)) != len(ids)
        ):
            raise DataError("Invalid or changing NCBI SRA search results")
        total = int(count)
        if (not ids and start < total) or start + len(ids) > total:
            raise DataError("Incomplete NCBI SRA search results")
        seen.update(ids)
        yield from ids
        start += len(ids)


def ncbi_report(
    client, target: str, *, fresh: bool = False
) -> Iterator[tuple[RunRecord, ElementTree.Element]]:
    """Yield public SRA run records with accession membership verified from EFetch."""
    if RUN.fullmatch(target):
        batches = [(target,)]
    else:
        uids = iter(_entrez_uids(client, target))
        batches = iter(lambda: tuple(islice(uids, 100)), ())
    for ids in batches:
        root = _xml(
            client,
            archive.EFETCH,
            {"db": "sra", "id": ",".join(ids), "retmode": "xml"},
            fresh=fresh,
        )
        if root.tag not in {"EXPERIMENT_PACKAGE_SET", "EXPERIMENT_PACKAGE"}:
            raise DataError("Invalid NCBI SRA package")
        packages = (
            [root]
            if root.tag == "EXPERIMENT_PACKAGE"
            else root.findall("EXPERIMENT_PACKAGE")
        )
        if not packages and root.find("RUN_SET/RUN") is not None:
            packages = [root]
        for package in packages:
            experiment = package.find("EXPERIMENT")
            sample = package.find("SAMPLE")
            study = package.find("STUDY")
            layout = package.find("EXPERIMENT/DESIGN/LIBRARY_DESCRIPTOR/LIBRARY_LAYOUT")
            title = package.findtext("EXPERIMENT/TITLE")
            for node in package.findall("RUN_SET/RUN"):
                if (run := _match(RUN, node.get("accession"))) is None:
                    raise DataError("Invalid NCBI SRA run accession")
                record = RunRecord(
                    run,
                    experiment=_external(experiment, EXPERIMENT),
                    archive_sample=_external(sample, ARCHIVE_SAMPLE),
                    biosample=_external(sample, BIOSAMPLE),
                    study=_external(study, STUDY),
                    bioproject=_external(study, PROJECT),
                    layout=layout[0].tag
                    if layout is not None and len(layout) == 1
                    else None,
                    title=title,
                )
                if target in record.accessions:
                    yield record, node


def _original_links(node: ElementTree.Element) -> Iterator[str]:
    if direct := node.get("url"):
        yield direct
    for alternative in node.findall("Alternatives"):
        url = alternative.get("url", "")
        if url.startswith("s3://") or alternative.get("access_type", "").casefold() in {
            "anonymous",
            "public",
        }:
            yield url


def _original(
    client, node: ElementTree.Element, run: str, name: str, *, fresh: bool
) -> ArchiveFile | Issue:
    restricted = False
    for link in dict.fromkeys(_original_links(node)):
        if link.startswith("s3://"):
            link = archive._public_s3(link)
        if not link.startswith(("https://", "http://", "ftp://")):
            continue
        url = archive._https(link)
        if not valid_transport_url(url) or archive._expired(url):
            continue
        try:
            response = private_head(client, url, fresh=fresh)
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            if status not in _UNAVAILABLE | _RESTRICTED:
                raise
            restricted |= status in _RESTRICTED
            continue
        size = node.get("size") or response.headers.get("content-length")
        entry = archive._file(
            name, url, size, node.get("md5"), sha256=node.get("sha256")
        )
        digests = _path_and_checksum(entry)
        if md5 := node.get("md5"):
            digests["md5"] = md5.lower()
        return ArchiveFile(
            name, url, entry.get("size_bytes"), digests, node.get("read_role")
        )
    code = ErrorCode.PRIVACY_RESTRICTION if restricted else ErrorCode.SOURCE_UNAVAILABLE
    return Issue(
        code,
        f"No anonymous public location for an original member of {run}",
        member=name,
        run=run,
    )


def ncbi_originals(
    client, run: str, node: ElementTree.Element, *, fresh: bool = False
) -> Inventory:
    files = []
    issues = []
    for item in node.findall("SRAFiles/SRAFile[@supertype='Original']"):
        name = None
        try:
            name = safe_relative(item.get("filename"))
            result = _original(client, item, run, name, fresh=fresh)
            if isinstance(result, ArchiveFile):
                files.append(result)
            else:
                issues.append(result)
        except (httpx.HTTPError, DataError, OperationError, ValueError) as exc:
            issues.append(replace(failure(exc, run, run=run), member=name))
    return _inventory(files, issues, run, "submitted")


def _sdl_urls(node: dict, run: str) -> tuple[list[tuple[bool, str]], bool]:
    links = []
    restricted = False
    if "locations" not in node:
        return links, restricted
    for location in archive._sdl_records(node, "locations", run):
        if (
            any(
                archive._requires(location.get(key))
                for key in (
                    "ceRequired",
                    "payRequired",
                    "rehydrationRequired",
                )
            )
            or "encryptedForProjectId" in location
            or location.get("region") == "dbgap"
        ):
            restricted = True
            continue
        url = location.get("link")
        if (
            not isinstance(url, str)
            or not url.startswith("https://")
            or not valid_transport_url(url)
        ):
            continue
        expiry = location.get("expirationDate") or location.get("expiration")
        if (
            archive._lite(location)
            or not archive._normalized_member(run, node["name"], url)
            or archive._expired(url, expiry)
        ):
            continue
        parts = urlsplit(url)
        links.append(
            (bool(expiry or parts.query or parts.path.startswith("/sdlr/")), url)
        )
    return links, restricted


def ncbi_normalized(client, run: str, *, fresh: bool = False) -> Inventory:
    response = private_get(
        client,
        archive.SDL,
        {
            "acc": run,
            "capability": "zqa:r",
            "filetype": "sra",
            "accept-alternate-locations": "yes",
        },
        fresh=fresh,
    )
    payload = archive._json(response, "SDL")
    if not isinstance(payload, dict):
        raise DataError("Invalid SDL response")
    results = [
        item
        for item in archive._sdl_records(payload, "result", run)
        if item.get("bundle") == run
    ]
    if not results:
        raise DataError("SDL response omitted the requested Run")
    files = []
    issues = []
    for result in results:
        status = result.get("status")
        if type(status) is not int:
            raise DataError("Invalid SDL status")
        if status in _RESTRICTED:
            issues.append(
                Issue(
                    ErrorCode.PRIVACY_RESTRICTION,
                    f"NCBI restricts SRA access for {run}",
                    run=run,
                )
            )
            continue
        if status in _UNAVAILABLE:
            continue
        if status != 200:
            raise DataError("Unexpected SDL status")
        for node in archive._sdl_records(result, "files", run):
            if (
                node.get("type") != "sra"
                or not archive._normalized_name(run, node.get("name"))
                or archive._lite(node)
                or node.get("accession", run) != run
            ):
                continue
            name = safe_relative(node["name"])
            if str(node.get("object", "")).startswith(("sragap|", "sragap_files|")):
                issues.append(
                    Issue(
                        ErrorCode.PRIVACY_RESTRICTION,
                        f"NCBI restricts SRA access for {run}",
                        member=name,
                        run=run,
                    )
                )
                continue
            links, restricted = _sdl_urls(node, run)
            if not links:
                code = (
                    ErrorCode.PRIVACY_RESTRICTION
                    if restricted
                    else ErrorCode.SOURCE_UNAVAILABLE
                )
                issues.append(
                    Issue(
                        code,
                        f"No anonymous public SRA location for {run}",
                        member=name,
                        run=run,
                    )
                )
                continue
            _, url = min(links)
            entry = archive._file(
                name, url, node.get("size"), node.get("md5"), sha256=node.get("sha256")
            )
            digests = _path_and_checksum(entry)
            if md5 := node.get("md5"):
                digests["md5"] = md5.lower()
            files.append(ArchiveFile(name, url, entry.get("size_bytes"), digests))
    inventory = _inventory(files, issues, run, "sra")
    if len(inventory.files) > 1:
        return Inventory(
            issues=(
                *inventory.issues,
                Issue(
                    ErrorCode.SOURCE_AMBIGUOUS,
                    f"Multiple normalized SRA members for {run}",
                    uncertain=True,
                    run=run,
                ),
            )
        )
    return inventory


def _geo_links(lines: list[str], match: re.Pattern[str]) -> set[str]:
    return {value for line in lines if (value := _match(match, line.strip()))}


def _values(lines: list[str], label: str) -> Iterator[str]:
    for line in lines:
        key, sep, value = line.partition("=")
        if sep and key.strip().casefold() == label.casefold():
            yield value.strip()


def _geo_sra(lines: Iterable[str]) -> set[str]:
    targets: set[str] = set()
    for line in lines:
        key, sep, value = line.partition(":")
        if sep and key.strip().casefold() == "sra":
            targets.update(_LINK.findall(value.upper()))
    return targets


def _sample_sections(lines: list[str]) -> Iterator[tuple[str, list[str]]]:
    sample = None
    section: list[str] = []
    for line in lines:
        if line.startswith("^"):
            if sample is not None:
                yield sample, section
            value = (
                line.partition("=")[2].strip()
                if line.upper().startswith("^SAMPLE")
                else ""
            )
            sample = _match(SAMPLE, value)
            section = []
        elif sample is not None:
            section.append(line)
    if sample is not None:
        yield sample, section


@dataclass(frozen=True)
class GeoTarget:
    accession: str
    samples: frozenset[str] = frozenset()
    series: frozenset[str] = frozenset()


def geo_targets(
    client, accession: str, *, wanted_samples: frozenset[str] = frozenset()
) -> tuple[tuple[GeoTarget, ...], tuple[Issue, ...]]:
    """Resolve sample and series SRA links while retaining unsuccessful GEO lookups."""
    targets: dict[str, tuple[set[str], set[str]]] = defaultdict(lambda: (set(), set()))
    issues = []
    visited = set()
    pending = [accession]

    def fetch(value: str, target: str, *, sample: str | None = None) -> list[str]:
        try:
            return archive._geo_records(client, value, target)
        except (httpx.HTTPError, DataError, OperationError, ValueError) as exc:
            issue = failure(exc, value)
            issues.append(
                Issue(
                    issue.code,
                    issue.message,
                    issue.uncertain,
                    issue.retryable,
                    geo_samples=frozenset({sample}) if sample else frozenset(),
                )
            )
            return []

    def assign(sample: str, section: list[str], series: set[str]) -> bool:
        links = _geo_sra(_values(section, "!Sample_relation"))
        for link in links:
            samples, studies = targets[link]
            samples.add(sample)
            studies.update(series)
            studies.update(
                _geo_links(list(_values(section, "!Sample_series_id")), SERIES)
            )
        return bool(links)

    def missing(sample: str) -> None:
        issues.append(
            Issue(
                ErrorCode.SOURCE_UNAVAILABLE,
                f"No SRA link recorded for {sample}",
                geo_samples=frozenset({sample}),
            )
        )

    while pending:
        current = pending.pop()
        if current in visited:
            continue
        visited.add(current)
        own = fetch(
            current, "self", sample=current if SAMPLE.fullmatch(current) else None
        )
        if SAMPLE.fullmatch(current):
            section = next(
                (
                    section
                    for sample, section in _sample_sections(own)
                    if sample == current
                ),
                [],
            )
            if not assign(current, section, set()) and own:
                missing(current)
            continue
        linked = _geo_links(list(_values(own, "!Series_sample_id")), SAMPLE)
        relations = list(_values(own, "!Series_relation"))
        superseries = {
            series
            for line in relations
            if line.startswith("SuperSeries of:")
            for series in SERIES.findall(line)
        }
        pending.extend(sorted(superseries - visited))
        found = set()
        listed = set()
        for sample, section in _sample_sections(fetch(current, "gsm")):
            if (linked and sample not in linked) or (
                wanted_samples and sample not in wanted_samples
            ):
                continue
            listed.add(sample)
            if assign(sample, section, {current}):
                found.add(sample)
            elif sample not in linked:
                missing(sample)
        linked = linked & wanted_samples if wanted_samples else linked
        for sample in sorted(linked - found):
            own_sample = fetch(sample, "self", sample=sample)
            section = next(
                (
                    section
                    for key, section in _sample_sections(own_sample)
                    if key == sample
                ),
                [],
            )
            if not assign(sample, section, {current}):
                missing(sample)
        # Study-level GEO links are usable when GEO supplies no Sample membership.
        # Broadening an explicit sample set to an entire study would add unrelated Runs.
        if not linked and not listed and not wanted_samples and not superseries:
            for target in _geo_sra(relations):
                targets[target][1].add(current)
    return tuple(
        GeoTarget(target, frozenset(samples), frozenset(series))
        for target, (samples, series) in sorted(targets.items())
    ), tuple(issues)
