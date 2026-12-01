"""Reference catalogues and manifest-to-distribution resolution."""

import fnmatch
import re
from pathlib import PurePosixPath
from urllib.parse import quote, urlsplit

import httpx

from ..models import DataError, SpecError, source_url_is_shareable


def catalog_text(client, url):
    """A missing official catalogue means this release or directory is absent."""
    try:
        return client.get(url).text
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (404, 410):
            return None
        raise


def private_get(client, url, params=None, *, fresh=False):
    if hasattr(client, "get_private"):
        return client.get_private(url, params, fresh=fresh)
    return client.get(url, params=params)


def private_head(client, url, *, fresh=False):
    if hasattr(client, "head_private"):
        return client.head_private(url, fresh=fresh)
    return client.head(url)


def safe_relative(path):
    if (not isinstance(path, str) or not path or "\\" in path
            or any(ord(char) < 32 or ord(char) == 127 for char in path)
            or any(part in {"", ".", ".."} or re.match(r"[A-Za-z]:", part) for part in path.split("/"))):
        raise DataError(f"Unsafe path in provider catalogue: {path!r}")
    return path


def checksums(document, source, bsd=False):
    entries = {}
    for line in document.splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        if bsd:
            match = re.fullmatch(r"\s*(\d+)\s+(\d+)\s+(.+?)\s*", line)
            if not match:
                raise DataError(f"Invalid BSD checksum in {source}: {line}")
            value, blocks, path = match.groups()
            if int(value) > 65535:
                raise DataError(f"Invalid BSD checksum in {source}: {line}")
            checksum = f"bsd:{int(value)}:{int(blocks)}"
        else:
            match = re.fullmatch(r"([0-9a-fA-F]{32})\s+\*?(.+?)\s*", line)
            if not match:
                raise DataError(f"Invalid MD5 in {source}: {line}")
            value, path = match.groups()
            checksum = f"md5:{value.lower()}"
        path = safe_relative(path.removeprefix("./"))
        if path in entries and entries[path] != checksum:
            raise DataError(f"Conflicting checksums for {path} in {source}")
        entries[path] = checksum
    return entries


def normalized(value):
    return str(value or "").casefold().replace("_", " ").strip()


def file_format(filename):
    ext = PurePosixPath(filename.removesuffix(".gz").removesuffix(".bgz")).suffix[1:].lower()
    return {"fa": "fasta", "fna": "fasta", "faa": "fasta", "gff": "gff3"}.get(ext, ext or "text")


def metadata_matches(row, spec, aliases=None):
    aliases = aliases or {}
    return all(
        normalized(spec[key]) in {normalized(v) for v in (row.get(key), *aliases.get(key, ()))}
        for key in ("taxon", "species", "assembly", "annotation", "release", "format")
        if key in spec
    )


def make_row(metadata, directory, relative_path, checksum=None):
    relative_path = safe_relative(relative_path)
    filename = PurePosixPath(relative_path).name
    row = dict(metadata, filename=filename, relative_path=relative_path,
               url=f"{directory}/{quote(relative_path)}", format=file_format(filename))
    if checksum:
        row["checksum"] = checksum
    return row


def _matches_pattern(row, pattern):
    return (fnmatch.fnmatchcase(row["relative_path"], pattern)
            or ("/" not in pattern and fnmatch.fnmatchcase(row["filename"], pattern)))


def _providers():
    from . import ensembl, gencode, ncbi

    return {"ensembl": ensembl, "gencode": gencode, "ncbi_refseq": ncbi, "ncbi_genbank": ncbi}


def search_reference(client, spec, query=None):
    providers = _providers()
    wanted = [spec["provider"]] if "provider" in spec else list(providers)
    patterns = spec.get("files", [])
    rows = []
    for provider in wanted:
        if provider not in providers:
            raise SpecError(f"Unknown reference provider: {provider}")
        for row in providers[provider].search(client, dict(spec, provider=provider), query):
            if not patterns or any(_matches_pattern(row, glob) for glob in patterns):
                rows.append(row)
    return sorted(rows, key=lambda row: (row["provider"], row["unit"], row["relative_path"]))


def _published(row, client, manifests):
    checksum = row.get("checksum")
    if not checksum and "checksum_url" in row:
        url = row["checksum_url"]
        if url not in manifests:
            manifests[url] = checksums(catalog_text(client, url) or "", url)
        checksum = manifests[url].get(row.get("checksum_member", row["filename"]))
    if checksum and checksum.startswith("bsd:"):
        return {"bsd_sum": [int(value) for value in checksum.split(":")[1:]]}
    return {"checksum": checksum} if checksum else {}


def _distribution_label(row):
    fields = [row[key] for key in ("provider", "species", "assembly", "release", "annotation") if row.get(key)]
    return " / ".join(map(str, fields)) + f" [{row['unit']}]"


def _size(client, row):
    if row.get("size_bytes") is not None:
        return row["size_bytes"]
    if not _stable_archive_url(row["url"]):
        return None
    try:
        length = private_head(client, row["url"]).headers.get("content-length")
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code not in (405, 501):
            raise
        return None
    if length is None:
        return None
    if not re.fullmatch(r"\d+", length):
        raise DataError(f"Invalid Content-Length for {row['relative_path']}: {length!r}")
    return int(length)


def _stable_archive_url(url):
    parts = urlsplit(url)
    return not (parts.query or parts.fragment or parts.path.startswith("/sdlr/")) and source_url_is_shareable(url)


def resolve_reference(client, name, spec):
    rows = search_reference(client, spec)
    patterns = spec.get("files", [])
    if not rows:
        if patterns:
            raise SpecError(f"{name}: no official file matches {', '.join(map(repr, patterns))}")
        raise SpecError(f"{name}: no reference files match the declaration")
    units = {(row["provider"], row["unit"]): row for row in rows}
    if len(units) != 1:
        listing = "\n".join(f"  {_distribution_label(row)}" for row in units.values())
        raise SpecError(f"{name}: matched {len(units)} distributions; narrow the reference filters\n{listing}")
    missing = [glob for glob in patterns if not any(_matches_pattern(row, glob) for row in rows)]
    if missing:
        raise SpecError(f"{name}: no official file matches {', '.join(map(repr, missing))}")
    by_member = {}
    for row in rows:
        member = safe_relative(row["relative_path"])
        if by_member.setdefault(member, row) != row:
            raise DataError(f"{name}: conflicting catalogue entries for {member}")
    first = rows[0]
    resolved = {key: first[key] for key in ("provider", "release", "taxon", "species", "assembly", "annotation")
                if first.get(key) not in (None, "") and all(row.get(key) == first[key] for row in rows)}
    resolved["distribution"] = first["unit"]
    manifests = {}
    files = []
    for member, row in by_member.items():
        entry = {"member": member, **_published(row, client, manifests)}
        if _stable_archive_url(row["url"]):
            entry["url"] = row["url"]
        size = _size(client, row)
        if size is not None:
            entry["size_bytes"] = size
        files.append(entry)
    return {"resolved": resolved, "files": files}


def locked_member_matches(locked, location):
    for key in ("size_bytes", "bsd_sum"):
        if key in locked and key in location and locked[key] != location[key]:
            return False
    previous = locked.get("checksum", "")
    current = location.get("checksum", "")
    return not (previous and current and previous.partition(":")[0] == current.partition(":")[0]
                and previous != current)


def checksum_member(client, checksum_url, inventory_member, *, bsd=False):
    """Look up a released member and follow a redirected inventory to its new directory."""
    try:
        response = private_get(client, checksum_url, fresh=True)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (404, 410):
            return None
        raise
    digest = checksums(response.text, checksum_url, bsd=bsd).get(inventory_member)
    if digest is None:
        return None
    directory = str(response.url).split("?", 1)[0].rsplit("/", 1)[0]
    return {"url": f"{directory}/{quote(inventory_member)}", "checksum": digest}


class ProviderClient:
    def __init__(self, metadata_client):
        self.metadata = metadata_client

    def resolve(self, category, name, spec):
        from .reads import resolve_reads

        if category == "reference":
            return resolve_reference(self.metadata, name, spec)
        if category == "reads":
            return resolve_reads(self.metadata, name, spec)
        raise SpecError(f"{name}: no archive provider for {category}")

    def search_reference(self, spec, query=None):
        columns = ("provider", "species", "taxon", "assembly", "release", "annotation", "format")
        return [dict({key: row.get(key) for key in columns}, file=row["relative_path"])
                for row in search_reference(self.metadata, spec, query)]

    def search_reads(self, accession, format=None):
        from .reads import search_reads

        return search_reads(self.metadata, accession, format)

    def locate(self, resolved, spec, file):
        from .reads import locate_read

        if "run" in file:
            return locate_read(self.metadata, spec, file)
        provider = _providers().get(resolved.get("provider"))
        if provider is not None:
            row = provider.locate(self.metadata, resolved, file["member"])
            if row is not None and locked_member_matches(file, dict(row, **_published(row, self.metadata, {}))):
                return row["url"]
        raise DataError(f"Reference file {file['member']} no longer matches lock or has no public location")
