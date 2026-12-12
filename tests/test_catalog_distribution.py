"""Catalog CLI availability, package resource parity, and portable metadata."""

import argparse
import json
import socket
import tomllib
from importlib.metadata import distribution
from importlib.resources import files
from pathlib import Path

import pytest

from mona.application import catalog_commands
from mona.application.arguments import make_parser
from mona.cli import _OPERATIONS, main
from mona.contracts.cli import Operation, loads_envelope
from mona.core.snapshot import loads_snapshot

REPO = Path(__file__).resolve().parents[1]
CATEGORIES = {
    "tutorial",
    "human-reference",
    "mouse-reference",
    "other-reference",
    "public-sequencing",
    "study-supplement",
    "multi-file",
}


@pytest.fixture
def cli(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    for name in ("CACHE", "CONFIG", "DATA", "STATE"):
        monkeypatch.setenv(f"XDG_{name}_HOME", str(tmp_path / name.lower()))

    def forbid_network(*args, **kwargs):
        raise AssertionError("Catalog commands must not use the network")

    monkeypatch.setattr(socket, "getaddrinfo", forbid_network)

    def invoke(*args, code=0):
        assert main(["--json", *args]) == code
        output = capsys.readouterr()
        assert output.err == ""
        return loads_envelope(output.out)

    return invoke


def test_cli_catalog_contains_every_category_and_snapshot(cli, tmp_path):
    listing = cli("catalog", "list", "--details")
    assert listing.operation is Operation.CATALOG
    rows = listing.details.items
    assert {row["category"] for row in rows} == CATEGORIES
    assert len(rows) == listing.summary["entries"]
    assert listing.details.next_cursor is None
    root = catalog_commands._root()

    for row in rows:
        key = row["key"]
        show = cli("catalog", "show", key)
        assert show.operation is Operation.CATALOG
        details = show.summary
        assert details["distribution"] and details["version"]
        assert details["source_url"].startswith("https://")
        assert details["terms_url"].startswith("https://")
        assert details["citations"]
        assert details["next_steps"] == [
            f"mona catalog snapshot {key}",
            f"mona restore {row['snapshot']}",
        ]

        saved = cli("catalog", "snapshot", key)
        expected = root.joinpath(row["snapshot"]).read_bytes()
        result = (tmp_path / row["snapshot"]).read_bytes()
        assert result == expected
        snapshot = loads_snapshot(result)
        assert (
            saved.summary["snapshot_id"]
            == details["snapshot_id"]
            == snapshot.snapshot_id
        )
        assert (
            saved.summary["dataset_id"] == details["dataset_id"] == snapshot.dataset_id
        )
        assert len(snapshot.inputs) == details["logical_inputs"]
        assert (
            sum(content.size for content in {item.content for item in snapshot.inputs})
            == row["size_bytes"]
        )
        assert all(
            source.url.startswith("https://")
            for item in snapshot.inputs
            for source in item.sources
        )
        if row["category"] == "multi-file":
            assert len(snapshot.inputs) >= 2
            assert any(binding.kind == "ReferenceSet" for binding in snapshot.bindings)


def test_catalog_cli_pagination_filter_and_output_safety(cli, tmp_path):
    first = cli("catalog", "list", "--limit", "1")
    second = cli("catalog", "list", "--cursor", first.details.next_cursor)
    assert len(first.details.items) == 1
    assert first.details.items[0]["key"] not in {
        row["key"] for row in second.details.items
    }
    selected = cli("catalog", "list", "--category", "tutorial")
    assert [row["key"] for row in selected.details.items] == ["tutorial"]
    assert cli("catalog", "list", "--category", "absent").summary["entries"] == 0
    assert (
        cli("catalog", "show", "absent", code=1).diagnostics[0].code.value
        == "target_not_found"
    )
    assert (
        cli("catalog", "snapshot", "tutorial", "test.json", code=1)
        .diagnostics[0]
        .code.value
        == "invalid_path"
    )
    cli("catalog", "snapshot", "tutorial", "test.mona.json")
    exported = tmp_path / "test.mona.json"
    original = exported.read_bytes()
    assert (
        cli("catalog", "snapshot", "tutorial", str(exported), code=1)
        .diagnostics[0]
        .code.value
        == "path_conflict"
    )
    assert exported.read_bytes() == original


def test_catalog_corruption_and_absence_leave_other_commands_available(
    cli, tmp_path, monkeypatch
):
    installed = catalog_commands._root()
    catalog = tmp_path / "catalog"
    catalog.mkdir()
    monkeypatch.setattr(catalog_commands, "_root", lambda: catalog)
    assert cli("catalog", "list").summary["entries"] == 0

    entries = json.loads(installed.joinpath("index.json").read_bytes())["entries"]
    entry = next(row for row in entries if row["key"] == "tutorial")
    index = catalog / "index.json"
    index.write_text(json.dumps({"entries": [entry]}), encoding="utf-8")
    assert (
        cli("catalog", "show", "tutorial", code=1).diagnostics[0].code.value
        == "invalid_snapshot"
    )

    definition = catalog / entry["snapshot"]
    definition.write_bytes(installed.joinpath(entry["snapshot"]).read_bytes())
    entry["size_bytes"] += 1
    index.write_text(json.dumps({"entries": [entry]}), encoding="utf-8")
    assert (
        cli("catalog", "show", "tutorial", code=1).diagnostics[0].code.value
        == "invalid_snapshot"
    )

    entry["snapshot"] = "../tutorial.mona.json"
    index.write_text(json.dumps({"entries": [entry]}), encoding="utf-8")
    assert (
        cli("catalog", "list", code=1).diagnostics[0].code.value == "invalid_snapshot"
    )
    cli("init")
    assert (tmp_path / "mona.toml").is_file()


def test_catalog_distribution_metadata_and_wheel_resources(cli):
    project = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))[
        "project"
    ]
    conda = (REPO / "conda" / "recipe.yaml").read_text(encoding="utf-8")
    citation = (REPO / "CITATION.cff").read_text(encoding="utf-8")
    assert project["name"] == "mona-biodata"
    assert project["scripts"]["mona"] == "mona.cli:main"
    assert project["dependencies"] == ["httpx[socks]>=0.28.1,<1", "tomlkit>=0.11.1"]
    version = project["version"]
    assert f"  version: {version}" in conda.splitlines()
    assert f'version: "{version}"' in citation.splitlines()

    resource_root = files("mona")
    if Path(str(resource_root)).resolve() == REPO / "src" / "mona":
        return
    assert cli("--version").summary["version"] == version
    installed = distribution("mona-biodata")
    assert installed.version == version
    assert installed.metadata["License-Expression"] == "MIT"
    assert any(path.name == "LICENSE" for path in installed.files)
    catalog = resource_root.joinpath("catalog")
    checkout = REPO / "catalog"
    expected = {path.name for path in checkout.iterdir() if path.is_file()}
    assert {item.name for item in catalog.iterdir() if item.is_file()} == expected
    for name in sorted(expected):
        assert catalog.joinpath(name).read_bytes() == (checkout / name).read_bytes()


def test_every_cli_leaf_uses_a_registered_operation():
    def visit(parser, command=None):
        command = parser.get_default("command") or command
        groups = [
            action
            for action in parser._actions
            if isinstance(action, argparse._SubParsersAction)
        ]
        for group in groups:
            for child in group.choices.values():
                visit(child, command)
        if not groups and command and command != "help":
            Operation(_OPERATIONS.get(command, command.replace("-", "_")))

    visit(make_parser())


def test_live_receipt_matches_the_shipped_definitions():
    root = catalog_commands._root()
    entries = json.loads(root.joinpath("index.json").read_bytes())["entries"]
    expected = {
        (entry["key"], operation): (
            loads_snapshot(root.joinpath(entry["snapshot"]).read_bytes()).snapshot_id,
            entry["size_bytes"],
        )
        for entry in entries
        for operation in ("restore", "verify-public")
    }
    *records, total = (
        json.loads(line)
        for line in root.joinpath("live-verification.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    )
    for record in records:
        snapshot_id, size = expected.pop((record["key"], record["operation"]))
        assert record["snapshot_id"] == snapshot_id
        assert record["status"] == "success" and record["sha256_verified"] is True
        assert record["received_bytes"] == record["limit_bytes"] == size
    assert not expected
    size = sum(entry["size_bytes"] for entry in entries)
    assert total["entries"] == len(entries)
    assert total["restore_bytes"] == total["verify_public_bytes"] == size
    assert total["total_received_bytes"] == size * 2 <= total["global_limit_bytes"]
