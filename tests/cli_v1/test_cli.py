"""CLI acceptance for authoring, diagnostics, and storage maintenance."""

import json
from importlib.metadata import PackageNotFoundError, version

import pytest

from mona.cli import main
from mona.contracts.cli import loads_envelope
from mona.contracts.storage import StoreQuery
from mona.core.intent import read_intent
from mona.core.models import Content
from mona.core.snapshot import read_snapshot
from mona.storage.cache import PrivateCache


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    for variable in ("XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME"):
        monkeypatch.setenv(variable, str(tmp_path / variable.lower()))
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    return project


@pytest.fixture
def run(capsys):
    def invoke(*args, machine=True):
        command = [*map(str, args), "--json"] if machine else list(map(str, args))
        exit_status = main(command)
        output = capsys.readouterr()
        if machine:
            assert not output.err
            envelope = loads_envelope(output.out)
            assert envelope.exit_status == exit_status
            assert len(output.out.splitlines()) == 1
            return exit_status, envelope.to_dict()
        return exit_status, output.out + output.err

    return invoke


def test_at35_machine_and_human_results_share_outcomes(run, isolated):
    assert run("init")[0] == 0
    assert run("init", machine=False)[1].startswith("Success:")
    (isolated / "one.txt").write_text("one")
    (isolated / "two.txt").write_text("two")
    assert run("add", "local:one.txt", "local:two.txt")[0] == 0

    code, unresolved = run("status")
    assert (code, unresolved["status"]) == (4, "unresolved")
    assert unresolved["summary"]["available_inputs"] is None
    assert unresolved["summary"]["new_download_bytes"] is None
    assert run("status", machine=False)[1].startswith("Unresolved:")

    code, partial = run("sync", "--input", "one.txt", "--offline")
    assert (code, partial["status"]) == (3, "partial")
    assert partial["summary"]["pinned_inputs"] == 1
    assert partial["summary"]["pending_inputs"] == 2
    assert partial["delta"]["before"]["pending_id"] is None
    assert partial["delta"]["after"]["pending_id"] is not None
    assert run("status", machine=False)[1].startswith("Partial:")

    args = ("search", "https://archive.example.org/file", "--offline")
    code, unknown = run(*args)
    assert (code, unknown["status"]) == (5, "unknown")
    assert unknown["diagnostics"][0]["code"] == "offline"
    assert run(*args, machine=False)[1].startswith("Unknown:")

    assert run("resume", "--offline")[0] == 0
    assert run("verify")[0] == 0
    (isolated / "one.txt").write_text("ONE")
    one = next(
        item
        for item in read_snapshot(isolated / "inputs.mona.json").inputs
        if item.path == "one.txt"
    )
    failed, diagnostic = run("verify", "--path", "one.txt")
    assert (failed, diagnostic["status"]) == (1, "failed")
    assert diagnostic["diagnostics"][0]["code"] == "content_mismatch"
    errors = [
        row
        for row in diagnostic["diagnostics"]
        if row["code"] == "content_mismatch" and row["logical_input_id"] == one.id
    ]
    assert errors
    assert "retryable" in errors[0]
    assert run("verify", "--path", "one.txt", machine=False)[1].startswith("Failed:")


def test_private_args_do_not_echo_in_parse_or_source_errors(run, capsys):
    secret = "https://person:secret@example.org/file"
    code, failure = run("unknown-command", secret)
    assert code == 2
    assert failure["operation"] == "invocation"
    assert failure["diagnostics"][0]["code"] == "invalid_argument"
    assert "secret" not in json.dumps(failure)
    assert main(["--json", "add", "--project"]) == 2
    assert json.loads(capsys.readouterr().out)["operation"] == "invocation"
    assert run("init")[0] == 0
    code, failure = run("add", secret)
    assert code == 2
    assert "secret" not in json.dumps(failure)
    assert run("add", secret, machine=False)[1].find("secret") == -1


def test_at27_remove_rejects_unknown_key_and_preserves_comments_and_files(
    run, isolated
):
    assert run("init")[0] == 0
    assert run("add", "local:one.txt", "local:two.txt")[0] == 0
    manifest = isolated / "mona.toml"
    original = manifest.read_text()
    manifest.write_text(
        original.replace('key = "two.txt"', '# Keep this note.\nkey = "two.txt"')
    )
    original = manifest.read_bytes()
    before = isolated / "one.txt"
    before.write_text("data")
    assert run("remove", "one.txt", "missing")[0] == 1
    assert manifest.read_bytes() == original
    assert run("remove", "two.txt", "--dry-run")[0] == 0
    assert manifest.read_bytes() == original
    assert run("remove", "one.txt")[0] == 0
    assert "# Keep this note." in manifest.read_text()
    assert before.read_text() == "data"
    assert [request.key for request in read_intent(manifest).requests] == ["two.txt"]


def test_selection_removal_changes_only_one_group(run, isolated):
    one = isolated / "one.txt"
    one.write_text("stable")
    assert run("init")[0] == 0
    assert run("add", "local:one.txt")[0] == 0
    assert run("selection", "create", "pilot", "one.txt")[0] == 0
    assert run("selection", "create", "whole", "one.txt")[0] == 0
    assert run("sync", "--offline")[0] == 0
    snapshot = (isolated / "inputs.mona.json").read_bytes()
    assert run("selection", "remove", "pilot", "one.txt", "--dry-run")[0] == 0
    assert run("selection", "show", "pilot")[1]["details"]["items"][0]["members"] == [
        "request:one.txt"
    ]
    assert run("selection", "remove", "pilot", "one.txt")[0] == 0
    assert run("selection", "show", "pilot")[1]["details"]["items"][0]["members"] == []
    assert run("selection", "show", "whole")[1]["details"]["items"][0]["members"] == [
        "request:one.txt"
    ]
    assert (isolated / "inputs.mona.json").read_bytes() == snapshot
    assert one.read_text() == "stable"


def test_inventory_uses_explicit_scope_and_detail_pages(run, isolated):
    data = isolated / "data"
    data.mkdir()
    (data / "a").write_bytes(b"")
    (data / "b").write_bytes(b"known")
    (data / "excluded").write_bytes(b"elsewhere")
    scope = ("inventory", data, "--path", "a", "--path", "b", "--limit", "1")
    code, first = run(*scope)
    assert code == 0
    assert first["summary"]["files"] == 2
    assert first["details"]["items"][0]["size"] == 0
    cursor = first["details"]["next_cursor"]
    _, second = run(*scope, "--cursor", cursor)
    assert second["details"]["items"][0]["path"] == "b"
    assert second["details"]["next_cursor"] is None


def test_cache_removal_requires_an_independent_verified_copy(run, isolated):
    content = Content.from_bytes(b"source bytes")
    cache = PrivateCache()
    with cache.writer(StoreQuery("fixture", content)) as writer:
        writer.staging_path.write_bytes(b"source bytes")
        obj = writer.commit(content)
    identifier = f"{content.sha256}:{content.size}"
    assert run("cache", "verify")[0] == 0
    result = run("cache", "remove", identifier, "--apply")
    assert result[0] == 1
    assert result[1]["diagnostics"][0]["code"] == "last_known_copy"
    assert obj.path.read_bytes() == b"source bytes"
    same = isolated / "same"
    same.hardlink_to(obj.path)
    assert run("cache", "remove", identifier, "--recovery", same, "--apply")[0] == 1
    same.unlink()
    copy = isolated / "copy"
    copy.write_bytes(b"source bytes")
    assert run("register", copy, "--expected-sha256", content.sha256)[0] == 0
    assert run("cache", "remove", identifier)[0] == 0
    assert obj.path.exists()
    assert run("cache", "remove", identifier, "--apply")[0] == 0
    assert not obj.path.exists()
    assert copy.read_bytes() == b"source bytes"


def test_version_and_progressive_help(run):
    try:
        installed = version("mona-biodata")
    except PackageNotFoundError:
        installed = "development checkout"
    assert run("--version")[1]["summary"]["version"] == installed
    _, root_help = run("--help", machine=False)
    assert "sync (get)" in root_help
    assert "--approval" not in root_help
    _, advanced_help = run("help", "plan", machine=False)
    assert "--approval" in advanced_help
    assert "--max-download-bytes" in advanced_help


def test_binding_selects_logical_sample_and_capture_preserves_relationships(
    run, isolated
):
    assert run("init")[0] == 0
    (isolated / "one.txt").write_bytes(b"one")
    (isolated / "two.txt").write_bytes(b"two")
    assert run("add", "local:one.txt", "local:two.txt")[0] == 0
    assert run("bind", "set", "my-run", "Run", "file=one.txt")[0] == 0
    assert (
        run(
            "bind",
            "set",
            "sample-node",
            "Sample",
            "run=two.txt",
            "--sample-key",
            "case-a",
        )[0]
        == 1
    )
    assert (
        run(
            "bind",
            "set",
            "sample-node",
            "Sample",
            "run=my-run",
            "--sample-key",
            "case-a",
        )[0]
        == 0
    )
    assert run("sync", "--offline")[0] == 0
    code, result = run("capture", "analysis.mona.json", "--sample", "case-a")
    assert code == 0, result
    snapshot = read_snapshot(isolated / "analysis.mona.json")
    assert [item.path for item in snapshot.inputs] == ["one.txt"]
    assert sorted(node.kind for node in snapshot.bindings) == ["Run", "Sample"]
    assert (isolated / "analysis.data" / "one.txt").read_bytes() == b"one"
    assert not (isolated / "analysis.data" / "two.txt").exists()
    report = json.loads((isolated / "analysis.listing" / "normalized.json").read_text())
    assert report["tables"]["inputs"][0]["logical_sample_key"] == "case-a"


def test_rediscovery_registers_bytes_and_adopts_layout_only_on_request(run, isolated):
    original = isolated / "original.txt"
    original.write_bytes(b"retained")
    assert run("init")[0] == 0
    assert run("add", "local:original.txt")[0] == 0
    assert run("sync", "--offline")[0] == 0
    pin = read_snapshot(isolated / "inputs.mona.json")
    directory = isolated / "existing"
    directory.mkdir()
    relocated = directory / "renamed.txt"
    original.rename(relocated)
    assert run("rediscover", directory, "--input", "original.txt")[0] == 0
    assert run("rediscover", directory, "--input", "original.txt", "--apply")[0] == 0
    assert read_snapshot(isolated / "inputs.mona.json").snapshot_id == pin.snapshot_id
    status, result = run(
        "rediscover",
        directory,
        "--input",
        "original.txt",
        "--apply",
        "--adopt-placement",
    )
    assert status == 0, result
    adopted = read_snapshot(isolated / "inputs.mona.json")
    assert adopted.snapshot_id != pin.snapshot_id
    assert adopted.dataset_id == pin.dataset_id
    assert adopted.inputs[0].id == pin.inputs[0].id
    assert adopted.inputs[0].path == "existing/renamed.txt"
    assert relocated.read_bytes() == b"retained"
