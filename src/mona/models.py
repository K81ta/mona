"""Validation and serialization for the TOML manifest and JSON lock."""

import errno
import json
import os
import re
import tomllib
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from urllib.parse import parse_qsl, unquote, urlsplit


class SpecError(ValueError):
    """A declaration, lock, or selection is invalid."""


class DataError(RuntimeError):
    """An I/O or remote data operation failed."""


VERSION = 3
CATEGORIES = ("reference", "reads", "url", "local")
REFERENCE_PROVIDERS = ("ncbi_refseq", "ncbi_genbank", "ensembl", "gencode")
READ_FORMATS = ("ena_fastq", "submitted", "sra")
REFERENCE_FIELDS = ("provider", "assembly", "species", "taxon", "release", "annotation", "format")
ACCESSION = re.compile(r"(?:GSE|GSM|PRJNA|PRJEB|PRJDB|[SED]R[PXRS]|SAMN|SAMEA|SAMD)[0-9]+")
RUN = re.compile(r"[SED]RR[0-9]+")
EXPERIMENT = re.compile(r"[SED]RX[0-9]+")
GEO_SAMPLE = re.compile(r"GSM[0-9]+")
PLACEMENT_FIELDS = ("out", "out_dir")
RESERVED = frozenset({"mona.toml", "mona.lock", ".mona", ".mona-project.lock"})
FILE_FIELDS = (
    "path", "member", "archive", "run", "experiment", "sample", "geo_sample",
    "url", "size_bytes", "checksum", "checksum_source", "bsd_sum",
)
PROVIDER_PUBLISHED = "provider-published"
USER_DECLARED = "user-declared"
FIRST_ACQUISITION = "first-acquisition"
LOCAL_MEASUREMENT = "local-measurement"
CHECKSUM_SOURCES = (PROVIDER_PUBLISHED, USER_DECLARED, FIRST_ACQUISITION, LOCAL_MEASUREMENT)
_DOS_DEVICES = frozenset({
    "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
    *(f"{prefix}{suffix}" for prefix in ("COM", "LPT") for suffix in "123456789¹²³"),
})


def _table(value, field):
    if not isinstance(value, Mapping):
        raise SpecError(f"{field} must be an object or table")
    return value


def _keys(table, allowed, field):
    unexpected = set(table) - set(allowed)
    if unexpected:
        raise SpecError(f"{field} has unknown keys: {', '.join(sorted(map(str, unexpected)))}")


def _ordered(table, fields):
    return {key: table[key] for key in fields if key in table}


def _string(value, field):
    if not isinstance(value, str) or not value.strip():
        raise SpecError(f"{field} must be a nonempty string")
    if any(ord(char) < 32 or ord(char) == 127 or 0xD800 <= ord(char) <= 0xDFFF for char in value):
        raise SpecError(f"{field} contains an invalid character")
    return value


def _path(value, field, *, component=False, allow_root=False, pattern=False):
    value = _string(value, field)
    if allow_root and value == ".":
        return value
    parts = value.split("/")
    if ("\\" in value or any(part in ("", ".", "..") or ":" in part for part in parts)
            or (not pattern and any(_reserved_component(part) for part in parts))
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
    return first in RESERVED or first.startswith((".mona.toml.", ".mona.lock."))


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
            # Planned files often do not exist. Resolve as much of their path
            # as exists and leave payload availability to verification.
            resolved = (root / lexical).resolve()
    except RuntimeError as exc:
        raise SpecError(f"{field} has a symlink loop: {relative}") from exc
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise SpecError(f"{field} has a symlink loop: {relative}") from exc
        raise
    if not resolved.is_relative_to(root):
        raise SpecError(f"{field} escapes the project: {relative}")
    if _reserved(resolved.relative_to(root)):
        raise SpecError(f"{field} uses reserved project path: {relative}")
    return resolved


def project_path(project, relative):
    """Return the canonical project path for a valid, unreserved file path."""
    return _check_project_path(_path(relative, "file path"), "file path", project)


def _name(value):
    return _path(value, "dataset name", component=True)


def _version(value, field):
    if type(value) is not int or value != VERSION:
        raise SpecError(f"{field} must be integer {VERSION}")
    return value


def _choice(value, choices, field):
    if value not in choices:
        raise SpecError(f"{field} must be one of {', '.join(choices)}")
    return value


def _accession(value, pattern, field):
    if not pattern.fullmatch(_string(value, field)):
        raise SpecError(f"invalid {field}: {value!r}")
    return value


def _nonnegative(value, field):
    if type(value) is not int or value < 0:
        raise SpecError(f"{field} must be a nonnegative integer")
    return value


def _reference_fields(spec, where, fields=REFERENCE_FIELDS):
    for key in fields:
        if key not in spec:
            continue
        if key == "taxon":
            if type(spec[key]) is not int or spec[key] < 1:
                raise SpecError(f"{where}.taxon must be a positive integer")
        elif key == "provider":
            _choice(spec[key], REFERENCE_PROVIDERS, f"{where}.provider")
        else:
            _string(spec[key], f"{where}.{key}")


_SENSITIVE_QUERY = {
    "access_key", "access_token", "accesskey", "accesstoken", "apikey", "api_key",
    "auth", "authorization", "awsaccesskeyid", "client_secret", "credential",
    "credentials", "expires", "googleaccessid", "jwt", "key_pair_id", "oauth_token",
    "password", "policy", "refresh_token", "sas", "security_token", "sig", "signature", "token",
}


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


def _source_url(value, field):
    if not source_url_is_shareable(value):
        raise SpecError(f"{field} must be a shareable HTTP, HTTPS or FTP URL without credentials or signatures")


def url_filename(spec):
    basename = unquote(urlsplit(spec["url"]).path.rsplit("/", 1)[-1])
    try:
        return _path(basename, "URL basename", component=True)
    except SpecError:
        return "download"


def normalize_spec(category, name, value):
    _choice(category, CATEGORIES, "category")
    _name(name)
    where = f"{category}.{name}"
    spec = dict(_table(value, where))
    if category == "reference":
        fields = (*REFERENCE_FIELDS, "files", *PLACEMENT_FIELDS)
        _keys(spec, fields, where)
        _reference_fields(spec, where)
        if "files" in spec:
            patterns = spec["files"]
            if not isinstance(patterns, list) or not patterns:
                raise SpecError(f"{where}.files must be a nonempty array of patterns")
            spec["files"] = sorted({_path(pattern, f"{where}.files", pattern=True) for pattern in patterns})
    elif category == "reads":
        fields = ("accession", "format", *PLACEMENT_FIELDS)
        _keys(spec, fields, where)
        _accession(spec.get("accession"), ACCESSION, f"{where}.accession")
        spec["format"] = _choice(spec.get("format", "ena_fastq"), READ_FORMATS, f"{where}.format")
    elif category == "local":
        fields = ("path", "paths")
        _keys(spec, fields, where)
        if ("path" in spec) == ("paths" in spec):
            raise SpecError(f"{where} requires exactly one of path or paths")
        if "path" in spec:
            paths = [_path(spec["path"], f"{where}.path")]
        else:
            paths = spec["paths"]
            if not isinstance(paths, list) or not paths:
                raise SpecError(f"{where}.paths must be a nonempty array of paths")
            paths = [_path(path, f"{where}.paths") for path in paths]
            if len(paths) != len(set(paths)):
                raise SpecError(f"{where}.paths contains duplicate paths")
        spec = {"path": paths[0]} if len(paths) == 1 else {"paths": sorted(paths)}
    else:
        fields = ("url", "checksum", *PLACEMENT_FIELDS)
        _keys(spec, fields, where)
        _source_url(spec.get("url"), f"{where}.url")
        if "checksum" in spec:
            spec["checksum"] = normalize_checksum(spec["checksum"], f"{where}.checksum")
    if "out" in spec and "out_dir" in spec:
        raise SpecError(f"{where}: out and out_dir are mutually exclusive")
    for field in PLACEMENT_FIELDS:
        if field in spec:
            _path(spec[field], f"{where}.{field}", allow_root=field == "out_dir")
    return _ordered(spec, fields)


def local_paths(spec):
    """Return the explicit local paths from a normalized declaration."""
    return (spec["path"],) if "path" in spec else tuple(spec["paths"])


def destination(directory, name, category, spec):
    """Return the output path or dataset directory, if there is one."""
    if category == "local":
        paths = local_paths(spec)
        return paths[0] if len(paths) == 1 else None
    if "out" in spec:
        return spec["out"]
    return spec.get("out_dir", (PurePosixPath(directory) / name).as_posix())


def file_destination(directory, name, category, spec, file):
    if category == "local":
        return _path(file.get("path"), f"{name} file path")
    target = destination(directory, name, category, spec)
    if "out" in spec:
        return target
    parent = PurePosixPath(target)
    if category == "url":
        return (parent / url_filename(spec)).as_posix()
    member = _path(file.get("member"), "archive member")
    if category == "reads":
        parent /= _accession(file.get("run"), RUN, "run")
    return (parent / member).as_posix()


def _check_collisions(files, directories, project):
    """Compare both spelled-out and canonical paths to account for symlink aliases."""
    for base in (None, project) if project is not None else (None,):
        paths = {}
        for owner, relative in files:
            absolute = _check_project_path(relative, f"{owner} destination", base)
            key = Path(os.path.normcase(str(absolute)))
            if key in paths:
                prior_owner, prior_relative = paths[key]
                raise SpecError(
                    f"duplicate destination path: {prior_owner} ({prior_relative}) and {owner} ({relative})"
                )
            paths[key] = (owner, relative)
        for key, (owner, relative) in paths.items():
            for ancestor in key.parents:
                if ancestor in paths:
                    parent_owner, parent_relative = paths[ancestor]
                    raise SpecError(
                        f"destination path collision: {parent_owner} ({parent_relative}) "
                        f"is an ancestor of {owner} ({relative})"
                    )
        for owner, relative in directories:
            absolute = _check_project_path(relative, f"{owner} directory", base)
            key = Path(os.path.normcase(str(absolute)))
            for ancestor in (key, *key.parents):
                if ancestor in paths:
                    file_owner, file_relative = paths[ancestor]
                    raise SpecError(
                        f"file/directory collision: {file_owner} ({file_relative}) conflicts with {owner} ({relative})"
                    )


def validate_placements(directory, entries, project=None, *, resolved=None):
    """Check destinations using concrete members wherever they are already known."""
    _check_project_path(directory, "directory", project)
    files, directories = [], []
    for name, (category, spec) in entries.items():
        target = destination(directory, name, category, spec)
        if category != "local" and "out" not in spec:
            directories.append((name, target))
        if resolved is not None and name in resolved:
            files.extend((name, file["path"]) for file in resolved[name]["files"])
        elif category == "local":
            files.extend((name, path) for path in local_paths(spec))
        elif "out" in spec:
            files.append((name, target))
        elif category == "url":
            files.append((name, file_destination(directory, name, category, spec, {})))
    _check_collisions(files, directories, project)


def normalize_manifest(doc, *, project=None, check_placements=True):
    doc = _table(doc, "manifest")
    _keys(doc, {"version", "directory", *CATEGORIES}, "manifest")
    result = {
        "version": _version(doc.get("version"), "version"),
        "directory": _path(doc.get("directory", "data"), "directory", allow_root=True),
    }
    tables = {category: _table(doc.get(category, {}), category) for category in CATEGORIES}
    owners = {}
    for category, table in tables.items():
        for name in table:
            _name(name)
            if name in owners:
                raise SpecError(f"duplicate dataset name {name!r}: [{owners[name]}.{name}] and [{category}.{name}]")
            owners[name] = category
    entries = {}
    for category, table in tables.items():
        result[category] = {}
        for name in sorted(table):
            spec = normalize_spec(category, name, table[name])
            entries[name] = (category, spec)
            result[category][name] = spec
    if check_placements:
        validate_placements(result["directory"], entries, project)
    return result


def loads_manifest(content, *, project=None, check_placements=True):
    try:
        if isinstance(content, bytes):
            content = content.decode("utf-8")
        document = tomllib.loads(content)
    except (ValueError, RecursionError) as exc:
        raise SpecError(f"invalid mona.toml: {exc}") from exc
    return normalize_manifest(document, project=project, check_placements=check_placements)


def read_manifest(path):
    path = Path(path)
    return loads_manifest(path.read_bytes(), project=path.parent)


def normalize_checksum(value, field="checksum"):
    checksum = _string(value, field)
    if not re.fullmatch(r"(?:md5:[0-9a-fA-F]{32}|sha256:[0-9a-fA-F]{64})", checksum):
        raise SpecError(f"invalid checksum for {field}: expected md5: (32 hex digits) or sha256: (64 hex digits)")
    return checksum.lower()


def _validate_file(file, category, name, spec, directory):
    file = dict(_table(file, f"{name} file"))
    path = _path(file.get("path"), f"{name} file path")
    common = {"path", "size_bytes", "checksum", "checksum_source"}
    allowed = set(common)
    if category != "local":
        allowed.add("bsd_sum")
    if category in ("reference", "reads"):
        allowed.update(("member", "url"))
    if category == "reads":
        allowed.update(("run", "archive", "experiment", "sample", "geo_sample"))
    _keys(file, allowed, f"{name} file {path}")
    if "size_bytes" in file:
        _nonnegative(file["size_bytes"], f"{path} size_bytes")
    if "checksum" in file:
        file["checksum"] = normalize_checksum(file["checksum"], f"{path} checksum")
    source = file.get("checksum_source")
    if "checksum_source" in file:
        _choice(source, CHECKSUM_SOURCES, f"{path} checksum_source")
        if "checksum" not in file:
            raise SpecError(f"{path}: checksum_source requires a checksum")
        if (category == "local") != (source == LOCAL_MEASUREMENT):
            raise SpecError(f"{path}: checksum_source {source!r} is invalid for {category}")
        if source == FIRST_ACQUISITION and not file["checksum"].startswith("sha256:"):
            raise SpecError(f"{path}: first-acquisition checksum_source requires SHA-256")
        if source == USER_DECLARED and (category != "url" or "checksum" not in spec):
            raise SpecError(f"{path}: user-declared checksum_source requires a checksum in the URL declaration")
    if category == "url" and "checksum" in spec:
        if file.get("checksum") != spec["checksum"]:
            raise SpecError(f"{path}: locked checksum disagrees with the declared checksum")
        if source != USER_DECLARED:
            raise SpecError(f"{path}: declared checksum must have a user-declared checksum_source")
    if "bsd_sum" in file:
        checksum = file["bsd_sum"]
        if (not isinstance(checksum, list) or len(checksum) != 2
                or any(type(value) is not int for value in checksum)
                or not 0 <= checksum[0] <= 65535 or checksum[1] < 0):
            raise SpecError(f"{path}: bsd_sum must contain a 16-bit sum and a nonnegative block count")
        file["bsd_sum"] = list(checksum)

    if category == "local":
        if "size_bytes" not in file or not file.get("checksum", "").startswith("sha256:"):
            raise SpecError(f"{path}: local file requires its byte count and SHA-256")
    elif category in ("reference", "reads"):
        _path(file.get("member"), f"{path} archive member")
        if "url" in file:
            _source_url(file["url"], f"{path} url")
        if category == "reads":
            _accession(file.get("run"), RUN, f"{path} run")
            _choice(file.get("archive"), ("ena", "ncbi"), f"{path} archive")
            if "experiment" in file:
                _accession(file["experiment"], EXPERIMENT, f"{path} experiment")
            if "geo_sample" in file:
                _accession(file["geo_sample"], GEO_SAMPLE, f"{path} geo_sample")
            if "sample" in file:
                _string(file["sample"], f"{path} sample")

    if category != "local":
        expected = file_destination(directory, name, category, spec, file)
        if path != expected:
            raise SpecError(f"{name}: locked path {path!r} disagrees with expected path {expected!r}")
    return _ordered(file, FILE_FIELDS)


def with_checksum(file, checksum, source):
    """Attach a measured or inherited digest in canonical file-field order."""
    pinned = dict(file, checksum=checksum)
    if source is not None:
        pinned["checksum_source"] = source
    return _ordered(pinned, FILE_FIELDS)


def normalize_dataset(directory, name, dataset):
    dataset = _table(dataset, f"dataset {name}")
    category = _choice(dataset.get("category"), CATEGORIES, f"{name} category")
    expected_keys = {"category", "spec", "files"}
    if category == "reference":
        expected_keys.add("resolved")
    _keys(dataset, expected_keys, f"dataset {name}")
    spec = normalize_spec(category, name, dataset.get("spec"))
    result = {"category": category, "spec": spec}
    if category == "reference":
        resolved_fields = ("provider", "assembly", "release", "annotation", "species", "taxon", "distribution")
        resolved = _table(dataset.get("resolved"), f"{name} resolved")
        _keys(resolved, resolved_fields, f"{name} resolved")
        _reference_fields(resolved, f"{name} resolved", resolved_fields)
        provider = _choice(resolved.get("provider"), REFERENCE_PROVIDERS, f"{name} resolved.provider")
        if spec.get("provider", provider) != provider:
            raise SpecError(f"{name}: resolved provider disagrees with specification")
        if "distribution" in resolved and "://" in resolved["distribution"]:
            _source_url(resolved["distribution"], f"{name} resolved.distribution")
        result["resolved"] = _ordered(resolved, resolved_fields)
    records = dataset.get("files")
    if not isinstance(records, list) or not records:
        raise SpecError(f"{name}: files must be a nonempty array of objects")
    if len(records) != 1 and (category == "url" or "out" in spec):
        raise SpecError(f"{name}: expected one file, found {len(records)}")
    result["files"] = sorted(
        (_validate_file(file, category, name, spec, directory) for file in records),
        key=lambda file: file["path"],
    )
    if category == "local" and tuple(file["path"] for file in result["files"]) != local_paths(spec):
        raise SpecError(f"{name}: locked local file paths do not match the declared paths")
    return result


def validate_lock_layout(directory, datasets, project):
    """Check all concrete members and dataset directories of a normalized lock."""
    entries = {name: (dataset["category"], dataset["spec"]) for name, dataset in datasets.items()}
    validate_placements(directory, entries, project, resolved=datasets)


def validate_lock(lock, *, project=None):
    lock = _table(lock, "lock")
    _keys(lock, {"lock_version", "directory", "datasets"}, "lock")
    version = _version(lock.get("lock_version"), "lock_version")
    directory = _path(lock.get("directory"), "directory", allow_root=True)
    datasets = _table(lock.get("datasets"), "datasets")
    for name in datasets:
        _name(name)
    normalized = {name: normalize_dataset(directory, name, datasets[name]) for name in sorted(datasets)}
    validate_lock_layout(directory, normalized, project)
    return {"lock_version": version, "directory": directory, "datasets": normalized}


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
    return validate_lock(lock, project=project)


def read_lock(path):
    path = Path(path)
    return loads_lock(path.read_bytes(), project=path.parent)


def dump_lock(lock, *, project=None):
    return serialize_lock(validate_lock(lock, project=project))


def serialize_lock(lock):
    """Serialize normalized v3 records from the reader or planner."""
    return json.dumps(lock, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
