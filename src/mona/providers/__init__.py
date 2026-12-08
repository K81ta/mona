"""Reference catalogues and manifest-to-distribution resolution."""

import fnmatch
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from urllib.parse import quote

import httpx

from ..models import DataError, SpecError


@dataclass(frozen=True)
class LocatedSource:
    """Transfer location and integrity metadata kept in memory for one invocation."""

    url: str = field(repr=False)
    size_bytes: int | None = None
    checksum: str | None = None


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
        raise DataError("Unsafe path in provider catalogue")
    return path


def checksums(document, source, bsd=False, *, algorithm="md5", diagnostic=None, member=None):
    inventory = PurePosixPath(source.split("?", 1)[0].split("#", 1)[0]).name
    digits = {"md5": 32, "sha256": 64}[algorithm]
    entries = {}
    for number, line in enumerate(document.splitlines(), 1):
        if not line.strip() or line.startswith("#"):
            continue
        if bsd:
            match = re.fullmatch(r"\s*(\d+)\s+(\d+)\s+(.+?)\s*", line)
            if not match:
                raise DataError(f"Invalid BSD checksum in {inventory} at line {number}")
            value, blocks, path = match.groups()
            if int(value) > 65535:
                raise DataError(f"Invalid BSD checksum in {inventory} at line {number}")
            checksum = f"bsd:{int(value)}:{int(blocks)}"
        else:
            match = re.fullmatch(rf"([0-9a-fA-F]{{{digits}}})\s+\*?(.+?)\s*", line)
            if not match:
                name = "MD5" if algorithm == "md5" else "SHA-256"
                raise DataError(f"Invalid {name} in {inventory} at line {number}")
            value, path = match.groups()
            checksum = f"{algorithm}:{value.lower()}"
        path = path.removeprefix("./")
        if member is not None and path != member:
            continue
        try:
            safe_relative(path)
        except DataError:
            if diagnostic is None:
                raise
            diagnostic(f"ignoring unsafe catalogue path in {inventory} at line {number}")
            continue
        if path in entries and entries[path] != checksum:
            raise DataError(f"Conflicting checksums in {inventory} at line {number}")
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


def _distribution_label(row):
    fields = [row[key] for key in ("provider", "species", "assembly", "release", "annotation") if row.get(key)]
    return " / ".join(map(str, fields)) + f" [{row['unit']}]"


def _reference_source(row):
    provider = row["provider"]
    source = {"kind": "reference", "provider": provider}
    if provider == "gencode":
        source["release"] = row["release"]
    elif provider == "ensembl":
        source["release"] = row["release"]
        if row["release"].isdecimal():
            source.update(species=row["species"], assembly=row["assembly"])
        else:
            source.update(assembly=row["assembly_accession"], annotation_provider=row["annotation_provider"],
                          build=row["build"])
    else:
        source["assembly"] = row["assembly"]
        if row.get("annotation"):
            source["annotation"] = row["annotation"]
    return dict(source, member=safe_relative(row["relative_path"]))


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
    return {"files": [_reference_source(row) for row in by_member.values()]}


def inventory_member_location(client, checksum_url, inventory_member, *, bsd=False, algorithm="md5", unavailable=None):
    """Look up a released member and follow a redirected inventory to its new directory."""
    try:
        response = private_get(client, checksum_url, fresh=True)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (404, 410):
            return LocatedSource(unavailable) if unavailable is not None else None
        raise
    checksum = checksums(response.text, checksum_url, bsd=bsd, algorithm=algorithm,
                         member=inventory_member).get(inventory_member)
    if checksum is None:
        return None
    directory = str(response.url).split("?", 1)[0].rsplit("/", 1)[0]
    return LocatedSource(f"{directory}/{quote(inventory_member)}", checksum=None if bsd else checksum)


class ProviderClient:
    def __init__(self, metadata_client):
        from .zenodo import PinnedRecords

        self.metadata = metadata_client
        self._zenodo = PinnedRecords(metadata_client)

    def resolve(self, category, name, spec):
        from . import zenodo
        from .reads import resolve_reads

        if category == "reference":
            return resolve_reference(self.metadata, name, spec)
        if category == "reads":
            return resolve_reads(self.metadata, name, spec)
        if category == "zenodo":
            return zenodo.resolve(self.metadata, spec)
        raise SpecError(f"{name}: no archive provider for {category}")

    def search_reference(self, spec, query=None):
        columns = ("provider", "species", "taxon", "assembly", "release", "annotation", "format")
        return [dict({key: row.get(key) for key in columns}, file=row["relative_path"])
                for row in search_reference(self.metadata, spec, query)]

    def reference_inventory(self, spec, *, diagnostic):
        """Retain the inventory identity used to construct reproducible sources."""
        rows = search_reference(self.metadata, dict(spec, diagnostic=diagnostic))
        return [(dict(row, file=row["relative_path"]), _reference_source(row)) for row in rows]

    def search_reads(self, accession, distribution=None, *, diagnostic=None):
        from .reads import search_reads

        return search_reads(self.metadata, accession, distribution, diagnostic=diagnostic)

    def search_zenodo(self, spec, *, diagnostic=None):
        from . import zenodo

        return zenodo.search(self.metadata, spec, diagnostic=diagnostic)

    def locate_source(self, source):
        from .reads import locate_read

        kind = source["kind"]
        if kind == "url":
            return LocatedSource(source["url"], checksum=source.get("checksum"))
        if kind == "reads":
            return locate_read(self.metadata, source)
        if kind == "zenodo":
            return self._zenodo.locate(source)
        if kind == "reference":
            provider = _providers().get(source["provider"])
            member = source["member"]
            location = provider.locate(self.metadata, source, member) if provider is not None else None
            if location is not None:
                return location
            identity = " / ".join(source[key] for key in (
                "provider", "release", "species", "assembly", "annotation", "annotation_provider", "build"
            ) if key in source)
            raise DataError(f"Reference file {member} ({identity}) has no public location")
        raise DataError(f"No remote location for {kind} input")
