"""Discover NCBI RefSeq and GenBank distributions from Datasets and Genomes FTP."""

import re
from html.parser import HTMLParser
from pathlib import PurePosixPath
from urllib.parse import quote, unquote

import httpx

from ..models import DataError
from . import checksums, file_format, inventory_member_url, make_row, private_get

API = "https://api.ncbi.nlm.nih.gov/datasets/v2/genome"
FTP = "https://ftp.ncbi.nlm.nih.gov/genomes/all"
ACCESSION = re.compile(r"GC[AF]_\d{9}(?:\.\d+)?", re.IGNORECASE)
MODERN = re.compile(r"(GCF_\d{9}\.\d+)-(RS_\d{4}_\d{2}(?:_\d+)?)", re.IGNORECASE)
NUMERIC = re.compile(r"\d+(?:\.\d+)?")
SOURCE = {"ncbi_refseq": ("GCF", "refseq"), "ncbi_genbank": ("GCA", "genbank")}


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
            raise DataError(f"NCBI Datasets: {doc.get('message', doc['error'])}")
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


def _files(client, url):
    entries = _index(client, url)
    if not entries:
        return
    files = {name: "" for name, directory in entries if not directory}
    if "md5checksums.txt" in files:
        manifest = url + "md5checksums.txt"
        files.update(checksums(client.get(manifest).text, manifest))
    yield from sorted(files.items())


def _annotation_file(path):
    name = PurePosixPath(path).name.removesuffix(".gz")
    return bool(re.search(r"_(?:genomic\.(?:gff3?|gtf|gbff)|rna(?:_from_genomic)?\.|"
                          r"protein\.|cds_from_genomic\.|translated_cds\.|feature_(?:table|count)\."
                          r"|annotation_hashes\.)", name))


def _distribution(accession, annotation):
    return f"annotation:{accession}:{annotation}" if annotation else f"assembly:{accession}"


def search(client, spec, query=None):
    provider = spec["provider"]
    prefix, source = SOURCE[provider]
    assembly = str(spec.get("assembly", ""))
    requested_format = str(spec.get("format", "")).lower()
    query = str(query or "").strip()
    requested_annotation = str(spec.get("annotation", query if MODERN.fullmatch(query) else ""))
    scoped = any(spec.get(k) for k in ("assembly", "taxon", "species", "annotation"))
    filter_query = bool(query) and (scoped or ACCESSION.match(query))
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
        for url, archive_id in _directories(client, accession, taxon, species, archive):
            annotation_files = None
            for path, checksum in _files(client, url):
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
                        annotation_files = {
                            member: (directory, digest)
                            for directory, _ in _directories(client, accession, taxon, species, annotation)
                            for member, digest in _files(client, directory)
                        }
                    member_url, checksum = annotation_files.get(path, (url, checksum))
                metadata = {
                    "unit": _distribution(accession, annotation), "provider": provider,
                    "taxon": taxon, "species": species, "assembly": accession,
                    "release": release, "annotation": annotation,
                }
                row = make_row(metadata, member_url.rstrip("/"), path, checksum)
                if annotation and not archive_id and member_url == url:
                    # The ordinary assembly directory can switch to a newer
                    # annotation without moving the file. Resolve it again only
                    # while it still names this annotation release.
                    row["transient_url"] = True
                rows.append(row)
    return rows


def _locate_in_directories(client, directories, member):
    for url, _ in directories:
        entries, final = _index_snapshot(client, url, fresh=True)
        listed = {name for name, directory in entries if not directory}
        if "md5checksums.txt" in listed:
            member_url = inventory_member_url(client, final + "md5checksums.txt", member)
            if member_url is not None:
                return member_url
        if member in listed:
            return final + quote(member)
    return None


def locate(client, recipe, member):
    accession = recipe["assembly"]
    provider = recipe["provider"]
    prefix, source = SOURCE[provider]
    distribution = recipe["distribution"]
    annotation_prefix = f"annotation:{accession}:"
    annotation = distribution.removeprefix(annotation_prefix) if distribution.startswith(annotation_prefix) else ""
    taxon = recipe.get("taxon")
    species = recipe.get("species", "")
    if (not ACCESSION.fullmatch(accession) or "." not in accession or not accession.startswith(prefix)
            or distribution != _distribution(accession, annotation) or recipe.get("annotation", annotation) != annotation):
        return None
    if annotation:
        reports = None

        def assembly_reports():
            return [report for report in _reports(client, "accession", accession, source, historical=True, fresh=True)
                    if report["accession"] == accession]

        if not taxon:
            reports = assembly_reports()
            if reports:
                organism = reports[0].get("organism", {})
                taxon = organism.get("tax_id")
                species = species or organism.get("organism_name", "")
        url = _locate_in_directories(client, _directories(client, accession, taxon, species, annotation, fresh=True), member)
        if url:
            return url
        # Some files are present only in the current assembly directory. Reuse
        # that location only while it still belongs to the selected annotation.
        if reports is None:
            reports = assembly_reports()
        latest = [report.get("annotation_info", {}).get("name") or ""
                  for report in reports]
        if annotation not in {_archive_id(name, accession, species) or name for name in latest if isinstance(name, str)}:
            return None
    return _locate_in_directories(client, _directories(client, accession, taxon, species, "", fresh=True), member)
