"""Read packaged definitions or the equivalent source-checkout catalog."""

from __future__ import annotations

from importlib.resources import files
from pathlib import Path, PurePosixPath

from mona.contracts.diagnostics import ErrorCode
from mona.core.canonical import ValidationError, fields, integer, loads
from mona.core.models import portable_text, source_url
from mona.core.snapshot import loads_snapshot, write_snapshot

from .context import absolute
from .result import Result, error

_TEXT_FIELDS = {
    "key",
    "title",
    "category",
    "snapshot",
    "description",
    "distribution",
    "version",
}


def _root():
    packaged = files("mona").joinpath("catalog")
    if packaged.joinpath("index.json").is_file():
        return packaged
    return Path(__file__).resolve().parents[3] / "catalog"


def _entries(root):
    index = root.joinpath("index.json")
    if not index.is_file():
        return ()
    try:
        raw = fields(loads(index.read_bytes()), {"entries"})["entries"]
        if not isinstance(raw, list):
            raise ValidationError("Catalog entries require an array")
        entries = []
        keys = set()
        for entry in raw:
            item = fields(entry, _TEXT_FIELDS | {"source_url", "size_bytes"})
            for key in _TEXT_FIELDS:
                portable_text(item[key])
            source_url(item["source_url"])
            integer(item["size_bytes"])
            name = item["snapshot"]
            if (
                PurePosixPath(name).name != name
                or "\\" in name
                or name == "mona.pending.json"
                or not name.endswith(".mona.json")
                or item["key"] in keys
            ):
                raise ValidationError("Invalid catalog name")
            keys.add(item["key"])
            entries.append(item)
        return tuple(sorted(entries, key=lambda item: item["key"]))
    except ValidationError:
        raise error(
            ErrorCode.INVALID_SNAPSHOT, "The installed catalog index is invalid."
        ) from None


def _definition(root, entry):
    try:
        snapshot = loads_snapshot(root.joinpath(entry["snapshot"]).read_bytes())
        contents = {item.content for item in snapshot.inputs}
        measured_size = sum(content.size for content in contents)
        if (
            measured_size != entry["size_bytes"]
            or snapshot.metadata.title != entry["title"]
            or snapshot.metadata.description != entry["description"]
            or not snapshot.metadata.citations
            or not snapshot.metadata.license_url
        ):
            raise ValidationError("Catalog metadata disagrees with the Snapshot")
        return snapshot
    except (FileNotFoundError, ValidationError):
        raise error(
            ErrorCode.INVALID_SNAPSHOT, "The catalog definition is invalid."
        ) from None


def run(context, args):
    root = _root()
    entries = _entries(root)
    if args.action == "list":
        rows = tuple(
            {
                key: item[key]
                for key in (
                    "key",
                    "title",
                    "category",
                    "snapshot",
                    "description",
                    "size_bytes",
                )
            }
            for item in entries
            if args.category is None or item["category"] == args.category
        )
        return Result(
            {"entries": len(rows)},
            f"{len(rows)} catalog definition(s).",
            items=rows,
            show_items=True,
        )
    entry = next((item for item in entries if item["key"] == args.key), None)
    if entry is None:
        raise error(ErrorCode.TARGET_NOT_FOUND, "No catalog definition has that key.")
    snapshot = _definition(root, entry)
    data = {
        **entry,
        "snapshot_id": snapshot.snapshot_id,
        "dataset_id": snapshot.dataset_id,
        "logical_inputs": len(snapshot.inputs),
        "citations": [item.to_dict() for item in snapshot.metadata.citations],
        "terms_url": snapshot.metadata.license_url,
    }
    if args.action == "show":
        metadata = (
            f"{entry['title']}\n"
            f"{entry['description']}\n"
            f"{entry['distribution']} ({entry['version']}), {entry['size_bytes']:,} bytes\n"
            f"Source {entry['source_url']}\n"
            f"Terms {snapshot.metadata.license_url}\n"
            + "\n".join(f"Cite {item.title}" for item in snapshot.metadata.citations)
        )
        return Result(
            data,
            metadata,
            next_steps=(
                f"mona catalog snapshot {entry['key']}",
                f"mona restore {entry['snapshot']}",
            ),
        )
    output = absolute(args.output or entry["snapshot"])
    if not output.name.endswith(".mona.json") or output.name == "mona.pending.json":
        raise error(
            ErrorCode.INVALID_PATH, "Use a new output filename ending in .mona.json."
        )
    write_snapshot(output, snapshot)
    return Result(
        {**data, "output": str(output)},
        f"Saved {output.name}.",
        next_steps=(f"mona restore {output.name}",),
    )
