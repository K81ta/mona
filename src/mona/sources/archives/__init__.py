"""Shared helpers for archive catalogue parsers."""

import posixpath
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from urllib.parse import quote, unquote

import httpx

from mona.core.errors import DataError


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


def checksums(document, source, bsd=False, *, algorithm="md5", diagnostic=None, member=None, exact_members=()):
    inventory = PurePosixPath(source.split("?", 1)[0].split("#", 1)[0]).name
    digits = {"md5": 32, "sha256": 64}[algorithm]
    entries = {}
    exact = {posixpath.normpath(name).casefold() for name in exact_members}
    matched = set()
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
        alias = posixpath.normpath(unquote(path).replace("\\", "/")).casefold() if exact else None
        if alias in exact:
            if alias in matched or alias != path.casefold():
                raise DataError(f"Ambiguous requested member in {inventory}")
            matched.add(alias)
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
    return LocatedSource(f"{directory}/{quote(inventory_member)}", checksum=checksum)
