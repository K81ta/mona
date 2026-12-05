"""Expand an authoring request into concrete per-file source declarations."""

from collections.abc import Mapping

from .models import (
    SpecError,
    source_url_is_shareable,
    stable_archive_url,
    url_filename,
    validate_entries,
)


def _entries(entries):
    return [{"out": out, "source": source} for out, source in sorted(validate_entries(entries).items())]


def _validate_output(path):
    validate_entries([{"out": path, "source": {"kind": "local"}}])


def _path(root, member):
    return f"{root}/{member}" if root != "." else member


def expand(category, spec, *, resolve, out=None, out_dir=None, name=None):
    """Resolve archive metadata only and return validated declarations sorted by out."""
    if category == "local":
        if any(value is not None for value in (out, out_dir, name)):
            raise SpecError("local inputs use their supplied paths, without --out, --out-dir, or --name")
        paths = spec.get("paths")
        if not isinstance(paths, (list, tuple)) or not paths:
            raise SpecError("local inputs require one or more file paths")
        return _entries([{"out": path, "source": {"kind": "local"}} for path in paths])
    if out is not None and out_dir is not None:
        raise SpecError("--out and --out-dir cannot be used together")
    if out_dir is not None and not isinstance(out_dir, str):
        raise SpecError("--out-dir must be a project-relative directory")
    if name is not None and (not isinstance(name, str) or "/" in name):
        raise SpecError("--name must be one path component")
    # Reject invalid placement hints before reaching out to an archive.
    if out is not None:
        _validate_output(out)
    if out_dir is not None and out_dir != ".":
        _validate_output(f"{out_dir}/member")
    if name is not None:
        _validate_output(f"data/{name}/member")

    if category == "url":
        source = {"kind": "url", **{field: spec[field] for field in ("url", "checksum") if field in spec}}
        if "url" not in source:
            raise SpecError("URL inputs require a URL")
        if not source_url_is_shareable(source["url"]):
            raise SpecError("url must be a shareable HTTP, HTTPS or FTP URL without credentials or signatures")
        root = out_dir if out_dir is not None else ("data" if name is None else f"data/{name}")
        return _entries([{"out": out if out is not None else _path(root, url_filename(spec)), "source": source}])

    if category not in ("reads", "reference"):
        raise SpecError(f"unsupported input kind: {category}")
    label = name or spec.get("accession") or spec.get("provider") or category
    selected = resolve(category, label, spec)
    if not isinstance(selected, Mapping) or not isinstance(selected.get("files"), list):
        raise SpecError(f"{label}: resolution did not return a file list")
    files = selected["files"]
    if not files:
        raise SpecError(f"{label}: no files match the selection")
    if out is not None and len(files) != 1:
        raise SpecError(f"{label}: --out requires one file, but the selection has {len(files)}")

    entries = []
    if category == "reference":
        resolved = selected.get("resolved")
        if not isinstance(resolved, Mapping):
            raise SpecError(f"{label}: resolution did not identify a reference distribution")
        identity = {field: resolved[field] for field in
                    ("provider", "distribution", "assembly", "release", "annotation", "taxon", "species")
                    if field in resolved}
        default_root = f"data/{name or identity.get('provider') or 'reference'}"
    else:
        default_root = f"data/{name or spec.get('accession')}"
        read_format = spec.get("format")
        if read_format is None:
            read_format = "ena_fastq"
    root = out_dir if out_dir is not None else default_root

    for file in files:
        if not isinstance(file, Mapping) or not isinstance(file.get("member"), str):
            raise SpecError(f"{label}: resolution returned a file without a member name")
        source = {"kind": category, "member": file["member"]}
        if stable_archive_url(file.get("url")):
            source["url"] = file["url"]
        relative = source["member"]
        if category == "reads":
            source.update({field: file[field] for field in ("archive", "run") if field in file})
            source["format"] = read_format
            run = file.get("run")
            if out_dir is not None or name is not None or run != spec.get("accession"):
                relative = f"{run}/{relative}"
        else:
            source.update(identity)
        entries.append({"out": out if out is not None else _path(root, relative), "source": source})
    return _entries(entries)
