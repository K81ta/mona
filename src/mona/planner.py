"""Expand an authoring request into concrete per-file source declarations."""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from fnmatch import fnmatchcase

from .models import (
    ACCESSION,
    READ_DISTRIBUTIONS,
    RUN,
    ZENODO_RECORD,
    SpecError,
    normalize_source,
    url_filename,
    validate_entries,
)

_REFERENCE_COLUMNS = ("provider", "species", "taxon", "assembly", "release", "annotation", "format", "file", "source")
_READS_COLUMNS = ("accession", "run", "experiment", "sample", "geo_sample", "archive", "distribution", "file",
                  "size_bytes", "checksum", "status", "source")
_ZENODO_COLUMNS = ("record", "doi", "file", "size_bytes", "checksum", "status", "source")
_COLUMNS = {"reference": _REFERENCE_COLUMNS, "reads": _READS_COLUMNS, "zenodo": _ZENODO_COLUMNS}
_NCBI_PREFIXES = {"refseq": "GCF", "genbank": "GCA"}
_ASSEMBLY = r"GC[AF]_[0-9]{9}\.[1-9][0-9]*"
_MONTH = r"(?:0[1-9]|1[0-2])"
_ZENODO_DOI = re.compile(r"10\.5281/zenodo\.[1-9][0-9]*", re.IGNORECASE)


@dataclass(frozen=True)
class SourceArgument:
    kind: str
    value: str = field(repr=False)
    spec: dict = field(default_factory=dict, repr=False)


def parse_source(value):
    """Parse CLI shorthand without querying any catalogue."""
    if ":" not in value:
        _validate_output(value)
        return SourceArgument("local", value)
    scheme, _, target = value.partition(":")
    if scheme.casefold() in ("http", "https", "ftp") and target.startswith("//"):
        normalize_source({"kind": "url", "url": value})
        return SourceArgument("url", value)

    if scheme == "zenodo":
        if not (ZENODO_RECORD.fullmatch(target) or _ZENODO_DOI.fullmatch(target)):
            raise SpecError("zenodo: requires a numeric record ID or a Zenodo DOI")
        return SourceArgument("zenodo", value, {"target": target})
    if scheme == "reads":
        accession, separator, distribution = target.partition("@")
        if not ACCESSION.fullmatch(accession):
            raise SpecError("reads: requires a supported accession")
        if separator and distribution not in READ_DISTRIBUTIONS:
            raise SpecError(f"reads: distribution must be one of {', '.join(READ_DISTRIBUTIONS)}")
        return SourceArgument("reads", value, {"accession": accession, "distribution": distribution or "ena_fastq"})

    spec = {"provider": scheme}
    if scheme == "gencode":
        if not re.fullmatch(r"[Mm]?[0-9]+[A-Za-z]?", target):
            raise SpecError("gencode: requires a versioned release")
        spec["release"] = target[:1].upper() + target[1:].lower()
    elif scheme == "ensembl":
        release, _, identity = target.partition("/")
        if re.fullmatch(r"[0-9]+", release):
            match = re.fullmatch(r"([A-Za-z0-9_]+)(?:/([^/]+))?", identity)
            if match is None:
                raise SpecError("ensembl: numbered releases require RELEASE/SPECIES[/ASSEMBLY]")
            spec["species"] = match[1]
            if match[2]:
                spec["assembly"] = match[2]
        elif re.fullmatch(rf"[0-9]{{4}}-{_MONTH}", release):
            match = re.fullmatch(rf"({_ASSEMBLY})(?:/([^/]+)/([0-9]{{4}}_{_MONTH}))?", identity)
            if match is None:
                raise SpecError("ensembl: integrated releases require YYYY-MM/ACCESSION[/PROVIDER/BUILD]")
            spec["assembly"] = match[1]
            if match[2]:
                spec.update(annotation_provider=match[2], build=match[3])
        else:
            raise SpecError("ensembl: requires a numbered or YYYY-MM release")
        spec["release"] = release
        if match[2]:
            normalize_source({"kind": "reference", **spec, "member": "file"})
    elif scheme in _NCBI_PREFIXES:
        assembly, separator, annotation = target.partition("@")
        prefix = _NCBI_PREFIXES[scheme]
        if not re.fullmatch(rf"{prefix}_[0-9]{{9}}\.[1-9][0-9]*", assembly):
            raise SpecError(f"{scheme}: requires a versioned {prefix} assembly accession")
        spec = {"provider": f"ncbi_{scheme}", "assembly": assembly}
        if separator:
            if scheme == "genbank":
                raise SpecError("genbank: does not accept an annotation release")
            spec["annotation"] = normalize_source(
                {"kind": "reference", **spec, "annotation": annotation, "member": "file"}
            )["annotation"]
    else:
        raise SpecError("source must be a project-relative path, a direct URL or a supported archive source")
    return SourceArgument("reference", value, spec)


def _archive_argument(source):
    if source["kind"] == "zenodo":
        return f"zenodo:{source['record']}"
    if source["kind"] == "reads":
        return f"reads:{source['run']}@{source['distribution']}"
    provider = source["provider"]
    if provider == "gencode":
        return f"gencode:{source['release']}"
    if provider == "ensembl":
        release = source["release"]
        if release.isdecimal():
            return f"ensembl:{release}/{source['species']}/{source['assembly']}"
        return f"ensembl:{release}/{source['assembly']}/{source['annotation_provider']}/{source['build']}"
    path = f"{provider.removeprefix('ncbi_')}:{source['assembly']}"
    if provider == "ncbi_refseq" and "annotation" in source:
        path += "@" + source["annotation"]
    return path


def _catalogue(source, client, diagnostic, *, for_search=False):
    spec = source.spec
    incomplete = False
    if source.kind == "reads":
        accession = spec["accession"]
        rows, messages, incomplete = client.search_reads(accession, spec["distribution"], diagnostic=diagnostic)
        for message in messages:
            diagnostic(f"unavailable: {message}")
        rows = [(row, {"kind": "reads", "run": row["run"], "archive": row["archive"],
                       "distribution": row["distribution"], "member": row["file"]})
                for row in rows if row["status"] != "unavailable"]
        prefix_run = not RUN.fullmatch(accession) or any(
            row["file"].startswith(f"{row['run']}/") for row, _ in rows
        )
        if prefix_run:
            rows = [(row | {"file": f"{row['run']}/{row['file']}"}, identity) for row, identity in rows]
    elif source.kind == "zenodo":
        rows = [(row, {"kind": "zenodo", "record": row["record"], "member": row["file"]})
                for row in client.search_zenodo(spec, diagnostic=diagnostic)]
    else:
        rows = client.reference_inventory(spec, diagnostic=diagnostic)

    entries = {}
    ambiguous = set()
    for row, identity in rows:
        path = row["file"]
        try:
            normalized = normalize_source(identity)
            _validate_output(f"data/{path}")
            argument = _archive_argument(normalized)
            parse_source(argument)
        except SpecError:
            if "://" in path:
                diagnostic("ignoring an unregistrable catalogue file path")
            else:
                diagnostic(f"ignoring unregistrable catalogue file {path!r}")
            continue
        key = (argument, path)
        if entries.setdefault(key, (row, normalized)) != (row, normalized):
            if for_search and key not in ambiguous:
                diagnostic(f"ambiguous catalogue file {path!r} for {argument}")
            ambiguous.add(key)
    return [(row | {"source": key[0]}, identity) for key, (row, identity) in entries.items()
            if not for_search or key not in ambiguous], incomplete, ambiguous


def _select(rows, files, globs, *, require_matches=False, allow_reads_prefix=False):
    selected = set()
    missing = []
    for path in files:
        matches = {i for i, (row, _) in enumerate(rows) if row["file"] == path}
        # A search on a broader reads accession prints run/member, while
        # searching the resulting run directly normally prints just member.
        if not matches and allow_reads_prefix:
            matches = {i for i, (row, source) in enumerate(rows) if f"{source['run']}/{source['member']}" == path}
        selected.update(matches)
        if not matches:
            missing.append(path)
    for pattern in globs:
        matches = {i for i, (row, _) in enumerate(rows)
                   if fnmatchcase(row["file"] if "/" in pattern else row["file"].rsplit("/", 1)[-1], pattern)}
        selected.update(matches)
        if not matches:
            missing.append(pattern)
    if require_matches and missing:
        raise SpecError(f"no file matches {', '.join(map(repr, missing))}")
    return [item for i, item in enumerate(rows) if i in selected] if files or globs else rows


def search_archive(source, *, client, files=(), globs=(), diagnostic):
    if source.kind not in _COLUMNS:
        raise SpecError("search requires an archive source")
    rows, incomplete, _ = _catalogue(source, client, diagnostic, for_search=True)
    selected = _select(rows, files, globs)
    return _COLUMNS[source.kind], [row for row, _ in selected], incomplete and not (files or globs)


def expand_source(source, *, client, files=(), globs=(), out=None, out_dir=None, checksum=None, diagnostic):
    if source.kind == "local":
        spec = {"paths": [source.value]}
    elif source.kind == "url":
        spec = {"url": source.value}
        if checksum is not None:
            spec["checksum"] = checksum
    else:
        spec = source.spec

    def resolve(_category, _name, _spec):
        rows, incomplete, ambiguous = _catalogue(source, client, diagnostic)
        if incomplete and not (files or globs):
            raise SpecError("select available reads with --file or --glob")
        selected = _select(rows, files, globs, require_matches=True,
                           allow_reads_prefix=source.kind == "reads" and RUN.fullmatch(spec["accession"]))
        for row, _ in selected:
            if (row["source"], row["file"]) in ambiguous:
                raise SpecError(f"ambiguous catalogue file {row['file']!r} for {row['source']}")
        return {"files": [identity for _, identity in selected]}

    return expand(source.kind, spec, resolve=resolve, out=out, out_dir=out_dir)


def _entries(entries):
    return [{"out": out, "source": source} for out, source in sorted(validate_entries(entries).items())]


def _validate_output(path):
    validate_entries([{"out": path, "source": {"kind": "local"}}])


def _path(root, member):
    return f"{root}/{member}" if root != "." else member


def expand(category, spec, *, resolve, out=None, out_dir=None):
    """Resolve archive metadata only and return validated declarations sorted by out."""
    if category == "local":
        if out is not None or out_dir is not None:
            raise SpecError("local inputs use their supplied paths, without --out or --out-dir")
        paths = spec.get("paths")
        if not isinstance(paths, (list, tuple)) or not paths:
            raise SpecError("local inputs require one or more file paths")
        return _entries([{"out": path, "source": {"kind": "local"}} for path in paths])
    if out is not None and out_dir is not None:
        raise SpecError("--out and --out-dir cannot be used together")
    if out_dir is not None and not isinstance(out_dir, str):
        raise SpecError("--out-dir must be a project-relative directory")
    # Reject invalid placement hints before reaching out to an archive.
    if out is not None:
        _validate_output(out)
    if out_dir is not None and out_dir != ".":
        _validate_output(f"{out_dir}/member")
    if category == "url":
        source = normalize_source({**spec, "kind": "url"})
        root = out_dir if out_dir is not None else "data"
        return _entries([{"out": out if out is not None else _path(root, url_filename(source)), "source": source}])

    if category not in ("reads", "reference", "zenodo"):
        raise SpecError(f"unsupported input kind: {category}")
    accession = spec.get("accession")
    label = accession or spec.get("provider") or category
    selected = resolve(category, label, spec)
    if not isinstance(selected, Mapping) or not isinstance(selected.get("files"), list):
        raise SpecError(f"{label}: resolution did not return a file list")
    files = selected["files"]
    if not files:
        raise SpecError(f"{label}: no files match the selection")
    if out is not None and len(files) != 1:
        raise SpecError(f"{label}: --out requires one file, but the selection has {len(files)}")

    entries = []
    for file in files:
        source = normalize_source(file, f"{label} resolved source")
        if source["kind"] != category:
            raise SpecError(f"{label}: resolution did not return a {category} source")
        relative = source["member"]
        if category == "reads":
            if out_dir is not None or source["run"] != accession:
                relative = f"{source['run']}/{relative}"
            default_root = f"data/{accession}"
        elif category == "zenodo":
            default_root = f"data/zenodo/{source['record']}"
        else:
            default_root = f"data/{source['provider']}"
        root = out_dir if out_dir is not None else default_root
        entries.append({"out": out if out is not None else _path(root, relative), "source": source})
    return _entries(entries)
