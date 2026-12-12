"""Exercise adoption, immutable imports and anonymous public restoration through the CLI."""

from __future__ import annotations

import base64
import json
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from mona.contracts.storage import StoreQuery
from mona.core.intent import read_intent
from mona.core.models import Content, Selection, Source
from mona.core.snapshot import read_snapshot, write_snapshot


def _success(mona_cli, *args):
    code, envelope = mona_cli(*args)
    assert code == 0, envelope
    return envelope


def _adopt(mona_cli, root, **payloads):
    root.mkdir()
    for name, payload in payloads.items():
        (root / name).write_bytes(payload)
    _success(mona_cli, "adopt", root, "--format", "files", "--offline", "--apply")
    return read_snapshot(root / "inputs.mona.json")


def test_at08_at33_publish_verifies_real_source_bytes_independently(tmp_path, mona_cli, mona_origin):
    payload = b"pinned research bytes"
    root = tmp_path / "local"
    original = _adopt(mona_cli, root, a=payload)
    content = original.inputs[0].content
    with mona_cli.cache.writer(StoreQuery("local", content=content)) as writer:
        writer.staging_path.write_bytes(payload)
        writer.commit(content)
    mona_origin.payloads["/bad"] = b"X" * len(payload)
    before = mona_origin.body_calls.copy()
    publication = tmp_path / "public.mona.json"
    preview = _success(
        mona_cli, "publish", root / "inputs.mona.json", "--rebind", f"a={mona_origin.url}/bad", "--dry-run",
    )
    assert preview["summary"]["expected_download_bytes"] == len(payload)
    assert mona_origin.body_calls == before
    code, failed = mona_cli(
        "publish", root / "inputs.mona.json", "--rebind", f"a={mona_origin.url}/bad", "--output", publication,
        "--apply", "--details", "--max-download-bytes", len(payload),
    )
    assert code == 1 and not publication.exists()
    assert failed["details"]["items"][0]["status"] == "mismatch"
    assert read_snapshot(root / "inputs.mona.json") == original
    mona_origin.payloads["/good"] = payload
    _success(
        mona_cli, "publish", root / "inputs.mona.json", "--rebind", f"a={mona_origin.url}/good", "--output", publication,
        "--apply", "--max-download-bytes", len(payload),
    )
    public = read_snapshot(publication)
    assert public.dataset_id == original.dataset_id
    assert public.inputs[0].id == original.inputs[0].id
    assert public.inputs[0].content == original.inputs[0].content
    assert public.snapshot_id != original.snapshot_id
    assert (root / "a").read_bytes() == payload
    mona_origin.payloads["/good"] = b"X" * len(payload)
    code, report = mona_cli("verify-public", publication, "--max-download-bytes", len(payload), "--details")
    assert code == 1 and report["summary"]["publicly_restored"] is False
    assert report["details"]["items"][0]["status"] == "mismatch"
    assert mona_origin.body_calls["/good"] == 2


def test_at34_public_sources_budget_and_machine_readable_report(tmp_path, mona_cli, mona_origin):
    payloads = {"a": b"the first data", "b": b"the other data"}
    root = tmp_path / "data"
    local = _adopt(mona_cli, root, **payloads)
    sources = tuple(replace(item, sources=(Source("url", url=f"{mona_origin.url}/{item.path}"),)) for item in local.inputs)
    snapshot = replace(local, inputs=sources)
    path = tmp_path / "archived.mona.json"
    write_snapshot(path, snapshot)
    mona_origin.payloads["/a"] = payloads["a"]
    limit = sum(map(len, payloads.values()))
    code, preview = mona_cli("verify-public", path, "--dry-run", "--max-download-bytes", limit - 1)
    assert code != 0 and preview["diagnostics"][0]["code"] == "budget_exceeded"
    assert not mona_origin.body_calls
    report_path = tmp_path / "verification.json"
    code, envelope = mona_cli("verify-public", path, "--output", report_path, "--max-download-bytes", limit, "--details")
    assert code != 0 and envelope["summary"]["publicly_restored"] is False
    report = json.loads(report_path.read_text())
    assert report["snapshot_id"] == snapshot.snapshot_id
    assert report["received_bytes"] == len(payloads["a"])
    assert {row["status"] for row in report["sources"]} == {"verified", "unavailable"}
    assert len(report["failed_inputs"]) == 1
    assert read_snapshot(path) == snapshot


def test_at28_at29_import_copy_and_explicit_three_way_selection(tmp_path, mona_cli):
    upstream_dir = tmp_path / "upstream"
    source = _adopt(mona_cli, upstream_dir, reads=b"AAAA", excluded=b"BBBB")
    selected = next(item for item in source.inputs if item.path == "reads")
    upstream = replace(source, selections=(Selection("used", (selected.id,)),))
    immutable = tmp_path / "original.mona.json"
    write_snapshot(immutable, upstream)
    target = tmp_path / "target"
    _success(mona_cli, "init", target)
    _success(mona_cli, "import", immutable, "--project", target, "--selection", "used", "--prefix", "from-paper")
    assert not (target / "inputs.mona.json").exists()
    _success(mona_cli, "import", immutable, "--project", target, "--selection", "used", "--prefix", "from-paper", "--apply")
    local = read_snapshot(target / "inputs.mona.json")
    assert len(local.inputs) == 1 and local.inputs[0].path == "from-paper/reads"
    assert local.imports[0].snapshot_id == upstream.snapshot_id
    assert not (target / "from-paper").exists()
    _success(mona_cli, "import", immutable, "--project", target, "--selection", "used", "--prefix", "from-paper", "--apply")
    assert read_snapshot(target / "inputs.mona.json") == local
    immutable.unlink()
    revision = replace(upstream, inputs=tuple(
        replace(item, content=Content.from_bytes(b"CCCC"), sources=(Source("local"),)) if item.id == selected.id else item
        for item in upstream.inputs
    ))
    revised = tmp_path / "revised.mona.json"
    write_snapshot(revised, revision)
    reviewed = _success(mona_cli, "import", "compare", revised, "--project", target, "--details")
    fields = {row["field"]: row for row in reviewed["details"]["items"]}
    assert fields["content"]["disposition"] == "upstream_only"
    assert fields["path"]["disposition"] == "local_only"
    assert read_snapshot(target / "inputs.mona.json") == local
    _success(mona_cli, "import", "compare", revised, "--project", target, "--apply", "--take-upstream", fields["content"]["key"])
    updated = read_snapshot(target / "inputs.mona.json")
    assert updated.inputs[0].content == Content.from_bytes(b"CCCC")
    assert updated.inputs[0].path == local.inputs[0].path


def test_at37_adoption_url_metadata_requires_explicit_authorization(tmp_path, mona_cli, mona_origin):
    root = tmp_path / "adopt"
    root.mkdir()
    payload = b"local provenance bytes"
    (root / "data").write_bytes(payload)
    selector = f"{mona_origin.url}/source"
    mona_origin.payloads["/source"] = payload
    metadata = root / "record.tsv"
    metadata.write_text(f"path\turl\ndata\t{selector}\n")
    _success(mona_cli, "adopt", root, "--metadata", metadata, "--format", "tsv")
    assert not mona_origin.metadata_calls and not mona_origin.body_calls
    _success(mona_cli, "adopt", root, "--metadata", metadata, "--format", "tsv", "--allow-url-metadata")
    assert mona_origin.metadata_calls[("HEAD", selector)] == 1
    assert not mona_origin.body_calls


@pytest.mark.parametrize("generation", ["v1", "v2"])
def test_at30_fetchngs_adoption_preserves_data_and_uses_no_body_transfers(tmp_path, mona_cli, mona_origin, generation):
    fixtures = Path(__file__).resolve().parents[1] / "fixtures" / "sources" / "fetchngs"
    project = tmp_path / generation
    shutil.copytree(fixtures / generation, project)
    for name, encoded in json.loads((project / "payloads.json").read_text()).items():
        path = project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(base64.b64decode(encoded))
    preview = _success(mona_cli, "adopt", project, "--format", "fetchngs", "--offline", "--details")
    assert preview["summary"]["input_count"] > 0
    applied = _success(mona_cli, "adopt", project, "--format", "fetchngs", "--offline", "--apply")
    snapshot = read_snapshot(project / "inputs.mona.json")
    assert applied["summary"]["download_bytes"] == 0
    assert not mona_origin.body_calls and not mona_origin.metadata_calls
    for item in snapshot.inputs:
        assert Content.from_bytes((project / item.path).read_bytes()) == item.content
    assert read_intent(project / "mona.toml").fingerprint == snapshot.intent_fingerprint


def test_local_git_definition_is_pinned_and_never_runs_a_repository_hook(tmp_path, mona_cli, monkeypatch):
    repository = tmp_path / "repo"
    _adopt(mona_cli, repository, sample=b"only local")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def git(*args):
        return subprocess.run(["git", "-C", str(repository), *args], capture_output=True, check=True, text=True).stdout.strip()

    git("init", "-b", "data")
    git("add", "inputs.mona.json")
    git("-c", "user.email=mona@example.org", "-c", "user.name=Mona", "commit", "-m", "Initial definition")
    commit = git("rev-parse", "HEAD")
    hook = repository / ".git" / "hooks" / "post-checkout"
    hook.write_text("#!/bin/sh\nexit 9\n")
    hook.chmod(0o755)
    target = tmp_path / "independent"
    _success(mona_cli, "init", target)
    run = _success(mona_cli, "import", repository, "--git", "data", "--project", target, "--apply", "--offline")
    assert run["summary"]["commit"] == commit
    record, = read_snapshot(target / "inputs.mona.json").imports
    assert record.commit == commit and record.url is None



def test_checksum_adoption_emits_named_snapshot_without_hiding_current_definition(tmp_path, mona_cli, mona_origin):
    project = tmp_path / "existing"
    project.mkdir()
    payload = b"as independently measured"
    (project / "sample.fastq").write_bytes(payload)
    checksums = project / "checksums.txt"
    checksums.write_text(Content.from_bytes(payload).sha256 + "  sample.fastq\n")
    named = tmp_path / "analysis.mona.json"
    _success(mona_cli, "adopt", project, "--format", "checksums", "--metadata", checksums,
             "--as-local", "sample.fastq", "--apply", "--snapshot", named, "--offline")
    snapshot = read_snapshot(named)
    assert snapshot == read_snapshot(project / "inputs.mona.json")
    assert snapshot.inputs[0].content == Content.from_bytes(payload)
    assert not mona_origin.metadata_calls and not mona_origin.body_calls
