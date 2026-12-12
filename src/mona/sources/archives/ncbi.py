"""Discover NCBI RefSeq and GenBank distributions from Datasets and Genomes FTP."""

import re
from html.parser import HTMLParser
from pathlib import PurePosixPath
from urllib.parse import quote, unquote

import httpx

from mona.core.errors import DataError

from . import (
    LocatedSource,
    checksums,
    file_format,
    inventory_member_location,
    make_row,
    private_get,
    safe_relative,
)

API = "https://api.ncbi.nlm.nih.gov/datasets/v2/genome"
FTP = "https://ftp.ncbi.nlm.nih.gov/genomes/all"
ACCESSION = re.compile(r"GC[AF]_\d{9}(?:\.\d+)?", re.IGNORECASE)
MODERN = re.compile(r"(GCF_\d{9}\.\d+)-(RS_\d{4}_\d{2}(?:_\d+)?)", re.IGNORECASE)
NUMERIC = re.compile(r"\d+(?:\.\d+)?")
SOURCE = {"ncbi_refseq": ("GCF", "refseq"), "ncbi_genbank": ("GCA", "genbank")}
_CHECKSUM_FILES = (("md5checksums.txt", "md5"), ("sha256checksums.txt", "sha256"))


def _safe_path(path):
    return bool(path) and "\\" not in path and not any(
        p in ("", ".", "..") for p in path.split("/")
    ) and not any(ord(c) < 32 for c in path)


class _Index(HTMLParser):
    def __init__(self):
        super().__init__()
        self.entries = []

    def handle_starttag(self, tag, attrs):
        if tag != "a":
            return
        href = dict(attrs).get("href") or ""
        if not href or any(c in href for c in "?#:"):
            return
        value = unquote(href).removeprefix("./")
        name = value.removesuffix("/")
        if "/" not in name and _safe_path(name):
            self.entries.append((name, value.endswith("/")))


def _get(client, url, params=None, *, fresh=False):
    try:
        return private_get(client, url, params, fresh=True) if fresh else client.get(url, params=params)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (404, 410):
            return None
        raise


def _index_snapshot(client, url, *, fresh=False):
    response = _get(client, url, fresh=fresh)
    if response is None:
        return [], url
    index = _Index()
    index.feed(response.text)
    final = str(response.url).split("?", 1)[0].rstrip("/") + "/"
    return index.entries, final


def _index(client, url):
    return _index_snapshot(client, url)[0]


def _reports(client, resource, value, source, *, historical=False, text=None, fresh=False):
    url = f"{API}/{resource}/{quote(str(value), safe='')}/dataset_report"
    params = {"page_size": 1000, "filters.assembly_source": source}
    if historical:
        params["filters.assembly_version"] = "all_assemblies"
    if text:
        params["filters.search_text"] = text
    seen = set()
    while True:
        response = _get(client, url, params=params.copy(), fresh=fresh)
        if response is None:
            return
        try:
            doc = response.json()
        except ValueError as exc:
            raise DataError(f"Invalid NCBI Datasets JSON at {url}") from exc
        if not isinstance(doc, dict):
            raise DataError(f"Invalid NCBI Datasets response at {url}")
        if "error" in doc:
            raise DataError(f"NCBI Datasets reported an error at {url}")
        reports = doc.get("reports", [])
        if not isinstance(reports, list):
            raise DataError(f"Invalid NCBI Datasets reports at {url}")
        for report in reports:
            if (not isinstance(report, dict) or not isinstance(report.get("accession"), str)
                    or any(not isinstance(report.get(k, {}), dict)
                           for k in ("assembly_info", "organism", "annotation_info"))):
                raise DataError(f"Invalid NCBI assembly record at {url}")
            yield report
        token = doc.get("next_page_token", "")
        if not isinstance(token, str):
            raise DataError(f"Invalid NCBI Datasets page token at {url}")
        if not token:
            return
        if token in seen:
            raise DataError("NCBI Datasets returned a repeated page token")
        seen.add(token)
        params["page_token"] = token


def _norm(value):
    return " ".join(str(value).replace("_", " ").casefold().split())


def _catalog(client, spec, query, source):
    assembly = str(spec.get("assembly", ""))
    annotation = str(spec.get("annotation", ""))
    modern = MODERN.fullmatch(annotation)
    # An accession embedded in a published filename also identifies the assembly.
    query_acc = ACCESSION.match(query or "")
    if not assembly and modern:
        assembly = modern[1]
    if not assembly and query_acc:
        assembly = query_acc[0]
    if assembly:
        if ACCESSION.fullmatch(assembly):
            if assembly[:3].upper() != SOURCE[spec["provider"]][0]:
                return
            yield from _reports(client, "accession", assembly.upper(), source, historical=True)
        else:
            yield from _reports(client, "assembly_name", assembly, source, historical=True)
        return

    taxon = spec.get("taxon") or spec.get("species")
    if taxon:
        yield from _reports(client, "taxon", str(taxon).replace("_", " "), source,
                            historical=bool(annotation or spec.get("release")))
        return
    if query:
        found = False
        for report in _reports(client, "taxon", query.replace("_", " "), source):
            found = True
            yield report
        if found:
            return
    yield from _reports(client, "taxon", "1", source, text=query,
                        historical=bool(annotation or spec.get("release")))


def _archive_id(annotation, accession, species):
    if MODERN.fullmatch(annotation):
        return annotation.upper() if annotation.upper().startswith(accession + "-") else ""
    if re.fullmatch(r"RS_\d{4}_\d{2}(?:_\d+)?", annotation, re.IGNORECASE):
        return f"{accession}-{annotation.upper()}"
    if NUMERIC.fullmatch(annotation):
        return annotation
    prefix = f"NCBI {species} Annotation Release "
    if annotation.startswith(prefix) and NUMERIC.fullmatch(annotation[len(prefix):]):
        return annotation[len(prefix):]
    return ""


def _directories(client, accession, taxon, species, annotation, *, fresh=False):
    if annotation:
        release = _archive_id(annotation, accession, species)
        if not release or not taxon or not accession.startswith("GCF_"):
            return
        parent = f"{FTP}/annotation_releases/{taxon}/{quote(release, safe='')}/"
        if MODERN.fullmatch(release):
            yield parent, release
            return
    else:
        digits = accession.split("_")[1].split(".")[0]
        parent = f"{FTP}/{accession[:3]}/{digits[:3]}/{digits[3:6]}/{digits[6:]}/"
    entries, parent = _index_snapshot(client, parent, fresh=fresh)
    for name, directory in entries:
        if directory and name.startswith(accession + "_"):
            yield f"{parent}{quote(name, safe='')}/", release if annotation else ""


def _files(client, url, *, diagnostic=None):
    entries = _index(client, url)
    if not entries:
        return
    files = {}
    for name, directory in entries:
        if directory:
            continue
        try:
            safe_relative(name)
        except DataError:
            if diagnostic is None:
                raise
            diagnostic("ignoring an unsafe NCBI catalogue path")
            continue
        files[name] = ""
    inventories = [(name, algorithm) for name, algorithm in _CHECKSUM_FILES if name in files]
    for name, algorithm in inventories:
        manifest = url + name
        files.update(checksums(client.get(manifest).text, manifest, algorithm=algorithm, diagnostic=diagnostic))
    yield from sorted(files.items())


def _annotation_file(path):
    name = PurePosixPath(path).name.removesuffix(".gz")
    return bool(re.search(r"_(?:genomic\.(?:gff3?|gtf|gbff)|rna(?:_from_genomic)?\.|"
                          r"protein\.|cds_from_genomic\.|translated_cds\.|feature_(?:table|count)\."
                          r"|annotation_hashes\.)", name))


def _distribution(accession, annotation):
    return f"annotation:{accession}:{annotation}" if annotation else f"assembly:{accession}"


def _catalogue_files(client, accession, taxon, species, annotation, latest, diagnostic):
    members = set()
    for url, archive_id in _directories(client, accession, taxon, species, annotation):
        for path, checksum in _files(client, url, diagnostic=diagnostic):
            members.add(path)
            yield url, archive_id, path, checksum

    # Retain the annotation identity when its public copy lives only in the
    # assembly catalogue. This must match the fallback used by locate().
    if accession.startswith("GCF_") and annotation and (_archive_id(annotation, accession, species) or annotation) == latest:
        for url, _ in _directories(client, accession, taxon, species, ""):
            for path, checksum in _files(client, url, diagnostic=diagnostic):
                if path not in members:
                    yield url, latest, path, checksum


def search(client, spec, query=None):
    provider = spec["provider"]
    prefix, source = SOURCE[provider]
    assembly = str(spec.get("assembly", ""))
    requested_format = str(spec.get("format", "")).lower()
    query = str(query or "").strip()
    requested_annotation = str(spec.get("annotation", query if MODERN.fullmatch(query) else ""))
    scoped = any(spec.get(k) for k in ("assembly", "taxon", "species", "annotation"))
    filter_query = bool(query) and (scoped or ACCESSION.match(query))
    diagnostic = spec.get("diagnostic")
    rows = []
    visited = set()
    for report in _catalog(client, spec, query, source):
        accession = report["accession"]
        if (not ACCESSION.fullmatch(accession) or "." not in accession or not accession.startswith(prefix)
                or accession in visited):
            continue
        visited.add(accession)
        info, organism = report.get("assembly_info", {}), report.get("organism", {})
        taxon, species = organism.get("tax_id"), organism.get("organism_name", "")
        release = info.get("release_date", "")
        aliases = (accession, accession.split(".")[0], info.get("assembly_name", ""),
                   info.get("synonym", ""))
        if assembly and _norm(assembly) not in map(_norm, aliases):
            continue
        if spec.get("taxon") and str(taxon) != str(spec["taxon"]):
            continue
        names = (species, organism.get("common_name", ""))
        if spec.get("species") and _norm(spec["species"]) not in map(_norm, names):
            continue
        if spec.get("release") and str(spec["release"]) != release:
            continue
        latest_name = report.get("annotation_info", {}).get("name") or ""
        if not isinstance(latest_name, str):
            raise DataError(f"Invalid NCBI annotation name for {accession}")
        latest = _archive_id(latest_name, accession, species) or latest_name
        archive = requested_annotation
        if provider == "ncbi_genbank" and requested_annotation in (latest, latest_name):
            archive = ""
        annotation_files = None
        for url, archive_id, path, checksum in _catalogue_files(
            client, accession, taxon, species, archive, latest, diagnostic,
        ):
            fmt = file_format(path)
            ext = PurePosixPath(path.removesuffix(".gz")).suffix.lstrip(".").lower()
            if requested_format and requested_format not in (fmt, ext):
                continue
            annotation = archive_id or (latest if _annotation_file(path) else "")
            if requested_annotation and not annotation:
                continue
            # Datasets already matched unscoped taxonomic names and free-text terms.
            terms = (taxon, *names, *aliases, annotation, release)
            match_metadata = any(_norm(query) in _norm(v) for v in terms if v)
            if filter_query and not match_metadata and _norm(query) not in _norm(path):
                continue
            member_url = url
            if annotation and not archive_id and provider == "ncbi_refseq":
                if annotation_files is None:
                    annotation_files = {}
                    for directory, _ in _directories(client, accession, taxon, species, annotation):
                        for member, digest in _files(client, directory, diagnostic=diagnostic):
                            previous = annotation_files.setdefault(member, (directory, digest))
                            if previous != (directory, digest):
                                raise DataError(f"Ambiguous NCBI member {member} in {annotation}")
                member_url, checksum = annotation_files.get(path, (url, checksum))
            metadata = {
                "unit": _distribution(accession, annotation), "provider": provider,
                "taxon": taxon, "species": species, "assembly": accession,
                "release": release, "annotation": annotation,
            }
            row = make_row(metadata, member_url.rstrip("/"), path, checksum)
            rows.append(row)
    return rows


def _locate_in_directories(client, directories, member):
    locations = set()
    for url, _ in directories:
        entries, final = _index_snapshot(client, url, fresh=True)
        listed = {name for name, directory in entries if not directory}
        for name, algorithm in reversed(_CHECKSUM_FILES):
            if name not in listed:
                continue
            location = inventory_member_location(client, final + name, member, algorithm=algorithm)
            if location is not None:
                locations.add(location)
                break
        else:
            if member in listed:
                locations.add(LocatedSource(final + quote(member)))
    if len(locations) > 1:
        raise DataError(f"Ambiguous NCBI member {member}")
    return next(iter(locations), None)


def locate(client, identity, member):
    accession = identity["assembly"]
    provider = identity["provider"]
    prefix, source = SOURCE[provider]
    annotation = identity.get("annotation", "")
    if not ACCESSION.fullmatch(accession) or "." not in accession or not accession.startswith(prefix):
        return None
    if annotation:
        reports = [report for report in _reports(client, "accession", accession, source, historical=True, fresh=True)
                   if report["accession"] == accession]
        if not reports:
            return None
        if any(report != reports[0] for report in reports[1:]):
            raise DataError(f"Conflicting NCBI assembly records for {accession}")
        organism = reports[0].get("organism", {})
        taxon, species = organism.get("tax_id"), organism.get("organism_name", "")
        location = _locate_in_directories(
            client, _directories(client, accession, taxon, species, annotation, fresh=True), member
        )
        if location is not None:
            return location
        # Some files are present only in the current assembly directory. Reuse
        # that location only while it still belongs to the selected annotation.
        latest = reports[0].get("annotation_info", {}).get("name") or ""
        if not isinstance(latest, str):
            raise DataError(f"Invalid NCBI annotation name for {accession}")
        if annotation != (_archive_id(latest, accession, species) or latest):
            return None
    return _locate_in_directories(client, _directories(client, accession, None, "", "", fresh=True), member)
