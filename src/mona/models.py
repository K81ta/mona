"""Validation and serialization for Mona's public TOML files."""

import os
import re
import tomllib
from collections.abc import Mapping
from copy import deepcopy
from pathlib import Path, PureWindowsPath
from urllib.parse import urlsplit

import tomlkit


class SpecError(ValueError):
    """A declaration, lock, or selection is invalid."""


class DataError(RuntimeError):
    """An I/O or remote data operation failed."""


def _table(value, field):
    if not isinstance(value, Mapping):
        raise SpecError(f"{field} must be a TOML table")
    return value


def _keys(table, allowed, field):
    unexpected = set(table) - set(allowed)
    if unexpected:
        names = ", ".join(sorted(map(str, unexpected)))
        raise SpecError(f"{field} has unknown keys: {names}")


def _string(value, field):
    if not isinstance(value, str) or not value.strip():
        raise SpecError(f"{field} must be a nonempty string")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise SpecError(f"{field} contains a control character")
    return value


def _path(value, field, *, component=False):
    value = _string(value, field)
    parts = value.split("/")
    if ("\\" in value or any(PureWindowsPath(part).drive for part in parts)
            or any(part in ("", ".", "..") for part in parts)
            or (component and len(parts) != 1)):
        raise SpecError(f"unsafe {field}: {value!r}")
    return value


def _version(value, field):
    if type(value) is not int or value != 2:
        if type(value) is int and value == 1:
            raise SpecError(f"v1 {field}: run mona migrate")
        raise SpecError(f"{field} must be integer 2")
    return value


def _read(path):
    try:
        with Path(path).open("rb") as source:
            return tomllib.load(source)
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise SpecError(f"invalid TOML in {path}: {exc}") from exc


def read_manifest(path: Path):
    return normalize_manifest(_read(path))


def read_lock(path: Path):
    return validate_lock(_read(path))


def dump_lock(lock):
    return tomlkit.dumps(validate_lock(lock))


CATEGORIES = ("reference", "reads", "local", "url")
REFERENCE_PROVIDERS = ("ncbi_refseq", "ncbi_genbank", "ensembl", "gencode")
READ_FORMATS = ("ena_fastq", "submitted", "sra")
REFERENCE_FIELDS = {"provider", "release", "taxon", "species", "assembly", "annotation", "format"}
ACCESSION = re.compile(r"(?:GSE|GSM|PRJNA|PRJEB|PRJDB|[SED]R[PXR]|SAMN|SAMEA|SAMD)[0-9]+")
RUN = re.compile(r"[SED]RR[0-9]+")


def _name(value):
    name = _path(value, "package name", component=True)
    if name == ".tmp":
        raise SpecError(".tmp is reserved for installation state")
    return name


def _choice(value, choices, field):
    if value not in choices:
        raise SpecError(f"{field} must be one of {', '.join(choices)}")
    return value


def _accession(value, pattern, field):
    if not pattern.fullmatch(_string(value, field)):
        raise SpecError(f"invalid {field}: {value!r}")
    return value


def _reference_fields(spec, where):
    for key in REFERENCE_FIELDS.intersection(spec):
        if key == "taxon":
            if type(spec[key]) is not int or spec[key] < 1:
                raise SpecError(f"{where}.taxon must be a positive integer")
        elif key == "provider":
            _choice(spec[key], REFERENCE_PROVIDERS, f"{where}.provider")
        else:
            _string(spec[key], f"{where}.{key}")


def _spec(category, name, value):
    where = f"{category}.{name}"
    spec = dict(_table(value, where))
    if category == "reads":
        _keys(spec, {"accession", "format"}, where)
        _accession(spec.get("accession"), ACCESSION, f"{where}.accession")
        _choice(spec.get("format"), READ_FORMATS, f"{where}.format")
    elif category == "local":
        _keys(spec, {"path"}, where)
        _path(spec.get("path"), f"{where}.path")
    elif category == "url":
        _keys(spec, {"url", "filename"}, where)
        _source_url(spec.get("url"), ftp=True)
        _path(url_filename(spec), f"{where}.filename", component=True)
    else:
        _keys(spec, REFERENCE_FIELDS | {"file", "files"}, where)
        _reference_fields(spec, where)
        if "file" in spec and "files" in spec:
            raise SpecError(f"{where}: file and files are mutually exclusive")
        if "file" in spec:
            _path(spec["file"], f"{where}.file")
        if "files" in spec:
            patterns = spec["files"]
            if not isinstance(patterns, list) or not patterns:
                raise SpecError(f"{where}.files must be a nonempty array of patterns")
            spec["files"] = [_path(pattern, f"{where}.files") for pattern in patterns]
    return spec


def url_filename(spec):
    return spec.get("filename", urlsplit(spec["url"]).path.rsplit("/", 1)[-1])


def normalize_manifest(doc):
    doc = _table(doc, "manifest")
    _keys(doc, {"version", "directory", *CATEGORIES}, "manifest")
    result = {
        "version": _version(doc.get("version"), "version"),
        "directory": _string(doc.get("directory", "data"), "directory"),
    }
    names = set()
    for category in CATEGORIES:
        entries = {}
        for name, value in _table(doc.get(category, {}), category).items():
            _name(name)
            if name in names:
                raise SpecError(f"duplicate package name: {name!r}")
            entries[name] = _spec(category, name, value)
            names.add(name)
        result[category] = entries
    return result


def _checksum(value, pending=False):
    checksum = _string(value, "checksum")
    if re.fullmatch(r"(?:md5:[0-9a-fA-F]{32}|sha256:[0-9a-fA-F]{64})", checksum):
        return
    bsd = re.fullmatch(r"bsd:([0-9]+):([0-9]+)", checksum)
    if pending and bsd and int(bsd[1]) <= 65535:
        return
    raise SpecError(f"invalid checksum {checksum!r}")


def _source_url(value, run=None, *, ftp=False):
    url = _string(value, "url")
    if run and url == f"sdl://{run}":
        return
    try:
        parts = urlsplit(url)
        port = parts.port
        if ((parts.scheme in ("https", "http") or (ftp and parts.scheme == "ftp")) and parts.hostname
                and parts.username is None and parts.password is None
                and not re.search(r"[\s\\]", url)
                and (port is None or port > 0)):
            return
    except ValueError:
        pass
    raise SpecError(f"invalid source URL: {url!r}")


def _validate_file(file, package, pending):
    _table(file, "files entry")
    category = package["category"]
    path = _path(file.get("path"), "file path")
    size = file.get("size_bytes")
    if "size_bytes" in file and (type(size) is not int or size < 0):
        raise SpecError(f"{path}: size_bytes must be a nonnegative integer")
    if not pending or "checksum" in file:
        _checksum(file.get("checksum"), pending)
    if category == "local":
        _keys(file, {"path", "size_bytes", "checksum"}, "local file")
        if path != package["spec"]["path"] or size is None or not file.get("checksum", "").startswith("sha256:"):
            raise SpecError(f"{path}: invalid local file identity")
        return path
    fields = {"path", "filename", "url", "size_bytes", "checksum"}
    if category == "reads":
        fields.update(("run", "geo_sample", "experiment"))
    _keys(file, fields, "files entry")
    filename = _path(file.get("filename"), "filename", component=True)
    parts = path.split("/")
    if len(parts) < 2 or parts[0] != package["name"] or parts[-1] != filename:
        raise SpecError(f"{path}: expected path inside {package['name']}/ ending in {filename!r}")
    run = None
    if category == "reads":
        run = _accession(file.get("run"), RUN, "run")
        if len(parts) != 3 or parts[1] != run:
            raise SpecError(f"{path}: reads path must include its run {run}")
        if "geo_sample" in file:
            _accession(file["geo_sample"], re.compile(r"GSM[0-9]+"), "geo_sample")
        if "experiment" in file:
            _accession(file["experiment"], re.compile(r"[SED]RX[0-9]+"), "experiment")
    _source_url(file.get("url"), run, ftp=category == "url")
    if category == "url":
        spec = package["spec"]
        if file["url"] != spec["url"] or path != f"{package['name']}/{url_filename(spec)}":
            raise SpecError(f"{path}: URL file disagrees with its declaration")
    return path


def _validate_package(value):
    package = dict(_table(value, "package"))
    name = _name(package.get("name"))
    category = _choice(package.get("category"), CATEGORIES, "category")
    fields = {"name", "category", "provider", "spec", "files"}
    resolved_fields = REFERENCE_FIELDS if category == "reference" else {"accession", "format"}
    if category in ("local", "url"):
        fields.remove("provider")
        resolved_fields = set()
        if not isinstance(package.get("files"), list) or len(package["files"]) != 1:
            raise SpecError(f"{name}: expected one {category} file")
    _keys(package, fields | resolved_fields, f"package {name}")
    package["spec"] = _spec(category, name, package.get("spec"))
    if category == "reference":
        _choice(package.get("provider"), REFERENCE_PROVIDERS, "provider")
        declared_provider = package["spec"].get("provider")
        if declared_provider is not None and package["provider"] != declared_provider:
            raise SpecError(f"{name}: provider disagrees with package spec")
        _reference_fields(package, name)
    elif category == "reads":
        _string(package.get("provider"), "provider")
        for key in ("accession", "format"):
            if package.get(key) != package["spec"][key]:
                raise SpecError(f"{name}: {key} disagrees with package spec")
    if not isinstance(package.get("files"), list) or not package["files"]:
        raise SpecError(f"{name}: files must be a nonempty array of tables")
    return package


def validate_lock(lock, *, pending=False):
    lock = _table(lock, "lock")
    _keys(lock, {"lock_version", "directory", "packages"}, "lock")
    version = _version(lock.get("lock_version"), "lock_version")
    directory = _string(lock.get("directory"), "directory")
    root = Path(directory).resolve()
    if not isinstance(lock.get("packages"), list):
        raise SpecError("packages must be an array of tables")
    packages = []
    names = set()
    paths = set()
    for value in lock["packages"]:
        package = _validate_package(value)
        name = package["name"]
        if name in names:
            raise SpecError(f"duplicate package name: {name!r}")
        names.add(name)
        for file in package["files"]:
            path = _validate_file(file, package, pending)
            # Compare both path namespaces relative to the project.
            if package["category"] == "local":
                path = Path.cwd() / path
                if path.is_relative_to(root / ".tmp") or path in (Path.cwd() / "mona.toml", Path.cwd() / "mona.lock", Path.cwd() / ".mona-project.lock"):
                    raise SpecError(f"local file uses a reserved project path: {path}")
            else:
                path = root / path
            path = os.path.normcase(str(path))
            if path in paths:
                raise SpecError(f"duplicate destination path: {path}")
            paths.add(path)
        packages.append(deepcopy(package))
    for path in paths:
        for parent in Path(path).parents:
            if str(parent) in paths:
                raise SpecError(f"destination path collision: {parent} is an ancestor of {path}")
    return {"lock_version": version, "directory": directory, "packages": packages}
