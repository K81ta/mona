"""Reference catalogues and manifest-to-distribution resolution."""

import fnmatch
import re
from pathlib import PurePosixPath
from urllib.parse import quote

import httpx

from ..models import DataError, SpecError


def catalog_text(client, url):
    """A missing official catalogue means this release or directory is absent."""
    try:
        return client.get(url).text
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            return None
        raise


def safe_relative(path):
    if (not isinstance(path, str) or not path or "\\" in path
            or any(c in path for c in "\x00\n\r\t")
            or any(part in {"", ".", ".."} for part in path.split("/"))):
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
    return fnmatch.fnmatchcase(row.get("relative_path", row["filename"]), pattern)


def search_reference(client, spec, query=None):
    from . import ensembl, gencode, ncbi

    providers = {"ensembl": ensembl, "gencode": gencode,
                 "ncbi_refseq": ncbi, "ncbi_genbank": ncbi}
    wanted = [spec["provider"]] if "provider" in spec else list(providers)
    patterns = spec.get("files", [spec["file"]] if "file" in spec else [])
    rows = []
    for provider in wanted:
        if provider not in providers:
            raise SpecError(f"Unknown reference provider: {provider}")
        for row in providers[provider].search(client, dict(spec, provider=provider), query):
            if not patterns or any(_matches_pattern(row, glob) for glob in patterns):
                rows.append(row)
    return sorted(rows, key=lambda row: (row["provider"], row["unit"], row["url"]))


def resolve_reference(client, name, spec):
    rows = search_reference(client, spec)
    if not rows:
        raise SpecError(f"{name}: no reference files match the declaration")
    units = {(row["provider"], row["unit"]) for row in rows}
    if len(units) != 1:
        raise SpecError(f"{name}: matched {len(units)} distributions; narrow the reference filters")
    if "files" in spec:
        for glob in spec["files"]:
            if not any(_matches_pattern(row, glob) for row in rows):
                raise SpecError(f"{name}: no official file matches {glob!r}")
    elif len(rows) != 1:
        raise SpecError(f"{name}: matched {len(rows)} files; select one file or specify files")

    extract = spec.get("extract", False)
    first = rows[0]
    package = {"name": name, "category": "reference", "provider": first["provider"],
               "spec": {"extract": False, **spec}, "files": []}
    for key in ("release", "taxon", "species", "assembly", "annotation", "format"):
        if first.get(key) not in (None, "") and all(row.get(key) == first[key] for row in rows):
            package[key] = first[key]
    manifests = {}
    destinations = set()
    for row in rows:
        path = safe_relative(row.get("relative_path", row["filename"]))
        if extract:
            if not path.lower().endswith((".gz", ".bgz")):
                raise SpecError(f"{name}: extract requires a gzip file: {path}")
            path = path.rsplit(".", 1)[0]
        if path in destinations:
            raise SpecError(f"{name}: multiple files would install to {path}")
        destinations.add(path)
        entry = {"path": f"{name}/{path}", "filename": row["filename"],
                 "url": row["url"], "extract": extract}
        checksum = row.get("checksum")
        if "checksum_url" in row:
            url = row["checksum_url"]
            if url not in manifests:
                manifests[url] = checksums(client.get(url).text, url)
            checksum = manifests[url].get(row["filename"])
            if not checksum:
                raise DataError(f"{row['filename']} missing from {url}")
        if checksum:
            entry["checksum"] = checksum
        size = row.get("size_bytes")
        if size is None:
            try:
                length = client.head(row["url"]).headers.get("content-length")
            except httpx.HTTPStatusError as exc:
                if not checksum or exc.response.status_code not in (405, 501):
                    raise
                length = None
            if length is not None:
                if not re.fullmatch(r"\d+", length):
                    raise DataError(f"Invalid Content-Length for {row['url']}: {length}")
                size = int(length)
        if size is not None:
            entry["size_bytes"] = size
        elif not checksum:
            raise DataError(f"Missing size and checksum for {row['url']}")
        package["files"].append(entry)
    return package
