"""Validation and serialization for the TOML manifest and JSON lock."""

import errno
import json
import os
import re
import tomllib
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit


class SpecError(ValueError):
    """A declaration, lock, or selection is invalid."""


class DataError(RuntimeError):
    """An I/O or remote data operation failed."""


SCHEMA_VERSION = 4
REFERENCE_PROVIDERS = ("ncbi_refseq", "ncbi_genbank", "ensembl", "gencode")
READ_FORMATS = ("ena_fastq", "submitted", "sra")
ACCESSION = re.compile(r"(?:GSE|GSM|PRJNA|PRJEB|PRJDB|[SED]R[PXRS]|SAMN|SAMEA|SAMD)[0-9]+")
RUN = re.compile(r"[SED]RR[0-9]+")
DATA_STAGE_PREFIX = ".mona-stage-"
_PROJECT_FILES = frozenset({"mona.toml", "mona.lock"})

_SOURCE_REQUIRED = {
    "local": ("kind",),
    "url": ("kind", "url"),
    "reads": ("kind", "archive", "run", "format", "member"),
    "reference": ("kind", "provider", "distribution", "member"),
}
_SOURCE_OPTIONAL = {
    "local": (),
    "url": ("checksum",),
    "reads": ("url",),
    "reference": ("assembly", "release", "annotation", "taxon", "species", "url"),
}
_RECORD_FIELDS = ("source", "size_bytes", "sha256")
_DOS_DEVICES = frozenset({
    "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
    *(f"{prefix}{suffix}" for prefix in ("COM", "LPT") for suffix in "123456789¹²³"),
})
_SENSITIVE_QUERY = {
    "access_key", "access_token", "accesskey", "accesstoken", "apikey", "api_key",
    "auth", "authorization", "awsaccesskeyid", "client_secret", "credential",
    "credentials", "expires", "googleaccessid", "jwt", "key_pair_id", "oauth_token",
    "password", "policy", "refresh_token", "sas", "security_token", "sig", "signature", "token",
}


def _table(value, field):
    if not isinstance(value, Mapping):
        raise SpecError(f"{field} must be an object or table")
    return value


def _keys(table, required, field, optional=()):
    unexpected = set(table) - set(required) - set(optional)
    missing = set(required) - set(table)
    errors = []
    if unexpected:
        errors.append(f"unknown keys: {', '.join(sorted(map(str, unexpected)))}")
    if missing:
        errors.append(f"missing required fields: {', '.join(sorted(missing))}")
    if errors:
        raise SpecError(f"{field} has {'; '.join(errors)}")


def _versioned_payload(value, field, version_key, payload_key):
    table = _table(value, field)
    _keys(table, (version_key, payload_key), field)
    version = table[version_key]
    if type(version) is not int or version != SCHEMA_VERSION:
        raise SpecError(f"{field}.{version_key} must be integer {SCHEMA_VERSION}")
    return table[payload_key]


def _string(value, field):
    if not isinstance(value, str) or not value.strip():
        raise SpecError(f"{field} must be a nonempty string")
    if any(ord(char) < 32 or ord(char) == 127 or 0xD800 <= ord(char) <= 0xDFFF for char in value):
        raise SpecError(f"{field} contains an invalid character")
    return value


def _choice(value, choices, field):
    if value not in choices:
        raise SpecError(f"{field} must be one of {', '.join(choices)}")
    return value


def _path(value, field, *, component=False):
    value = _string(value, field)
    parts = value.split("/")
    if ("\\" in value or any(part in ("", ".", "..") or ":" in part for part in parts)
            or any(_reserved_component(part) for part in parts)
            or (component and len(parts) != 1)):
        raise SpecError(f"unsafe {field}: {value!r}")
    return value


def _reserved_component(part):
    return (
        part.endswith((".", " "))
        or part.partition(".")[0].rstrip(" ").upper() in _DOS_DEVICES
        or any(char in part for char in '<>"|?*')
    )


def _reserved(relative):
    parts = relative.parts
    if not parts:
        return False
    first = parts[0].casefold()
    return (first in _PROJECT_FILES or first.startswith((".mona.toml.", ".mona.lock."))
            or any(part.casefold().startswith(DATA_STAGE_PREFIX) for part in parts))


def _check_project_path(relative, field, project=None):
    lexical = Path(relative)
    if _reserved(lexical):
        raise SpecError(f"{field} uses reserved project path: {relative}")
    if project is None:
        return lexical
    root = Path(project).resolve()
    try:
        try:
            resolved = (root / lexical).resolve(strict=True)
        except (FileNotFoundError, NotADirectoryError, PermissionError):
            # Availability is checked separately from path confinement.
            resolved = (root / lexical).resolve()
    except RuntimeError as exc:
        raise SpecError(f"{field} has a symlink loop: {relative}") from exc
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise SpecError(f"{field} has a symlink loop: {relative}") from exc
        raise
    if not resolved.is_relative_to(root):
        raise SpecError(f"{field} escapes the project: {relative}")
    if resolved == root:
        raise SpecError(f"{field} resolves to the project directory: {relative}")
    if _reserved(resolved.relative_to(root)):
        raise SpecError(f"{field} uses reserved project path: {relative}")
    return resolved


def project_path(project, relative):
    """Return the canonical project path for a valid, unreserved file path."""
    return _check_project_path(_path(relative, "file path"), "file path", project)


def destination_collisions(paths):
    """Yield (first, second, relation) for duplicate and ancestor destinations."""
    files = {}
    for out, path in paths.items():
        key = Path(os.path.normcase(path))
        if key in files:
            yield files[key], out, "duplicate"
        else:
            files[key] = out
    for key, out in files.items():
        for ancestor in key.parents:
            if ancestor in files:
                yield files[ancestor], out, "ancestor"


def _check_collisions(paths, project):
    """Compare declared and canonical paths to account for symlink aliases."""
    for base in (None, project) if project is not None else (None,):
        resolved = {out: _check_project_path(out, f"destination {out!r}", base) for out in paths}
        if collision := next(destination_collisions(resolved), None):
            first, second, relation = collision
            if relation == "duplicate":
                raise SpecError(f"duplicate destination path: {first!r} and {second!r}")
            raise SpecError(f"destination path collision: {first!r} is an ancestor of {second!r}")


def source_url_is_shareable(value):
    """Recognize public URLs without userinfo or common credentials/signatures."""
    try:
        url = _string(value, "url")
        parts = urlsplit(url)
        port = parts.port
        if (parts.scheme not in ("http", "https", "ftp") or not parts.hostname
                or parts.username is not None or parts.password is not None
                or parts.fragment or re.search(r"[\s\\]", url) or port == 0):
            return False
        for key, _ in parse_qsl(parts.query.replace(";", "&"), keep_blank_values=True):
            key = key.casefold().replace("-", "_")
            if key in _SENSITIVE_QUERY or key.startswith(("x_amz_", "x_goog_", "x_ms_")):
                return False
    except ValueError:
        return False
    return True


def _source_url(value, field, *, archive=False):
    if not source_url_is_shareable(value):
        raise SpecError(f"{field} must be a shareable HTTP, HTTPS or FTP URL without credentials or signatures")
    if archive and _has_archive_locator(value):
        raise SpecError(f"{field} must be a stable archive URL without a query or transient locator")


def _has_archive_locator(value):
    parts = urlsplit(value)
    return bool(parts.query or parts.path.startswith("/sdlr/"))


def stable_archive_url(value):
    """Recognize a public archive URL without an ephemeral locator."""
    return source_url_is_shareable(value) and not _has_archive_locator(value)


def url_filename(spec):
    basename = unquote(urlsplit(spec["url"]).path.rsplit("/", 1)[-1])
    try:
        return _path(basename, "URL basename", component=True)
    except SpecError:
        return "download"


def normalize_checksum(value, field="checksum"):
    checksum = _string(value, field)
    if not re.fullmatch(r"(?:md5:[0-9a-fA-F]{32}|sha256:[0-9a-fA-F]{64})", checksum):
        raise SpecError(f"invalid checksum for {field}: expected md5: (32 hex digits) or sha256: (64 hex digits)")
    return checksum.lower()


def _validate_reference(source, field):
    provider = _choice(source["provider"], REFERENCE_PROVIDERS, f"{field}.provider")
    distribution = _string(source["distribution"], f"{field}.distribution")
    if "://" in distribution:
        _source_url(distribution, f"{field}.distribution")
    for key in ("assembly", "release", "annotation", "species"):
        if key in source:
            _string(source[key], f"{field}.{key}")
    if "taxon" in source and (type(source["taxon"]) is not int or source["taxon"] < 1):
        raise SpecError(f"{field}.taxon must be a positive integer")
    if provider.startswith("ncbi_"):
        prefix = "GCF" if provider == "ncbi_refseq" else "GCA"
        if not re.fullmatch(rf"{prefix}_[0-9]{{9}}\.[1-9][0-9]*", source.get("assembly", "")):
            raise SpecError(f"{field}.assembly must be a versioned {prefix} assembly accession")
    else:
        release_pattern = r"[0-9]+|[0-9]{4}-[0-9]{2}" if provider == "ensembl" else r"M?[0-9]+[a-z]?"
        if not re.fullmatch(release_pattern, source.get("release", ""), re.IGNORECASE):
            raise SpecError(f"{field}.release must identify a versioned {provider} release")


def _validate_source(value, field):
    source = _table(value, field)
    if "kind" not in source:
        raise SpecError(f"{field} has missing required fields: kind")
    kind = _choice(source["kind"], tuple(_SOURCE_REQUIRED), f"{field}.kind")
    required, optional = _SOURCE_REQUIRED[kind], _SOURCE_OPTIONAL[kind]
    _keys(source, required, field, optional)
    if "url" in source:
        _source_url(source["url"], f"{field}.url", archive=kind in ("reads", "reference"))
    if kind == "url" and "checksum" in source:
        normalize_checksum(source["checksum"], f"{field}.checksum")
    if kind in ("reads", "reference"):
        _path(source["member"], f"{field}.member", component=kind == "reads")
    if kind == "reads":
        archive = _choice(source["archive"], ("ena", "ncbi"), f"{field}.archive")
        if not RUN.fullmatch(_string(source["run"], f"{field}.run")):
            raise SpecError(f"invalid {field}.run: {source['run']!r}")
        formats = READ_FORMATS if archive == "ena" else ("submitted", "sra")
        _choice(source["format"], formats, f"{field}.format")
    if kind == "reference":
        _validate_reference(source, field)
    return {key: source[key] for key in (*required, *optional) if key in source}


def validate_entries(entries, *, project=None):
    """Validate declarations and return the source for each output path."""
    sources = {}
    for index, value in enumerate(entries, 1):
        field = f"input[{index}]"
        entry = _table(value, field)
        _keys(entry, ("out", "source"), field)
        out = _path(entry["out"], f"{field}.out")
        if out in sources:
            raise SpecError(f"duplicate destination path: {out!r}")
        sources[out] = _validate_source(entry["source"], f"{field} ({out!r}).source")
    _check_collisions(sources, project)
    return sources


def loads_manifest(content, *, project=None):
    try:
        if isinstance(content, bytes):
            content = content.decode("utf-8")
        document = tomllib.loads(content)
    except (ValueError, RecursionError) as exc:
        raise SpecError(f"invalid mona.toml: {exc}") from exc
    entries = _versioned_payload(document, "manifest", "version", "input")
    if not isinstance(entries, list):
        raise SpecError("input must be an array of tables")
    return validate_entries(entries, project=project)


def read_manifest(path):
    path = Path(path)
    return loads_manifest(path.read_bytes(), project=path.parent)


def _validate_records(value, project=None):
    files = _table(value, "lock.files")
    records = {}
    for out, row in files.items():
        _path(out, "locked destination path")
        field = f"lock.files[{out!r}]"
        record = _table(row, field)
        _keys(record, _RECORD_FIELDS, field)
        size = record["size_bytes"]
        if type(size) is not int or size < 0:
            raise SpecError(f"{field}.size_bytes must be a nonnegative integer")
        sha256 = record["sha256"]
        if not isinstance(sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", sha256):
            raise SpecError(f"{field}.sha256 must contain 64 lowercase hex digits")
        records[out] = {
            "source": _validate_source(record["source"], f"{field}.source"),
            "size_bytes": size,
            "sha256": sha256,
        }
    _check_collisions(records, project)
    return {out: records[out] for out in sorted(records)}


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise SpecError(f"duplicate JSON key in mona.lock: {key!r}")
        result[key] = value
    return result


def _reject_json_constant(value):
    raise SpecError(f"invalid JSON constant in mona.lock: {value}")


def loads_lock(content, *, project=None):
    try:
        if isinstance(content, bytes):
            content = content.decode("utf-8")
        lock = json.loads(content, object_pairs_hook=_unique_object, parse_constant=_reject_json_constant)
    except SpecError:
        raise
    except (ValueError, RecursionError) as exc:
        raise SpecError(f"invalid mona.lock JSON: {exc}") from exc
    files = _versioned_payload(lock, "lock", "lock_version", "files")
    return _validate_records(files, project)


def read_lock(path):
    path = Path(path)
    return loads_lock(path.read_bytes(), project=path.parent)


def serialize_lock(records):
    """Serialize records by output path, with fixed record and source field order."""
    lock = {"lock_version": SCHEMA_VERSION, "files": _validate_records(records)}
    return json.dumps(lock, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
