"""Helpers for comparing captured analysis data and normalized listings."""

import json

from lifecycle_fixtures import verify_files

from mona.core.snapshot import read_snapshot


def data_paths(root):
    return {
        path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()
    }


def capture_inputs(run, output, *scope):
    result = run("capture", output, "--offline", *scope)
    definition = read_snapshot(output)
    target = output.with_name(output.name.removesuffix(".mona.json") + ".data")
    listing = target.with_suffix(".listing") / "normalized.json"
    assert result["summary"]["target"] == str(target)
    assert result["summary"]["listing"] == str(listing)
    assert data_paths(target) == {item.path for item in definition.inputs}
    verify_files(target, definition)
    tables = json.loads(listing.read_text())["tables"]
    assert {row["logical_input_id"] for row in tables["inputs"]} == {
        item.id for item in definition.inputs
    }
    assert {row["project_relative_path"] for row in tables["inputs"]} == data_paths(
        target
    )
    assert {row["actual_path"] for row in tables["inputs"]} == {
        str(target / item.path) for item in definition.inputs
    }
    [info] = tables["definition"]
    assert (
        info["snapshot_id"] == definition.snapshot_id
        and info["dataset_id"] == definition.dataset_id
    )
    assert info["complete"] is True and info["verified"] is True
    return definition, tables, target
