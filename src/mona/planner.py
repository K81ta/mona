"""Expand an authoring request into concrete per-file source declarations."""

from collections.abc import Mapping

from .models import SpecError, normalize_source, url_filename, validate_entries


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
