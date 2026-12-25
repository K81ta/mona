"""Migrate existing data and carry pinned definitions into a separate environment."""

import csv
import shutil
from collections import Counter
from hashlib import md5
from urllib.parse import urlsplit

from lifecycle_fixtures import (
    cold_storage,
    invoke,
    project_cli,
    sequencing_archive,
    snapshot,
    verify_files,
)

from mona.core.intent import read_intent
from mona.core.models import Content
from mona.core.snapshot import read_snapshot


def test_wf02_adopt_300_downloaded_runs_in_place(tmp_path, mona_cli, mona_origin):
    rows = sequencing_archive(mona_origin, 300)
    root = tmp_path / "existing-analysis"
    reads = root / "archive" / "original-names"
    reads.mkdir(parents=True)
    metadata = root / "acquisition.tsv"
    data = {}
    public = {}
    indeterminate = set()
    with metadata.open("w", newline="") as file:
        writer = csv.writer(file, delimiter="\t")
        writer.writerow(
            ("path", "provider", "accession", "distribution", "member", "md5")
        )
        for index, row in enumerate(rows):
            upstream = urlsplit(row["fastq_ftp"]).path
            member = upstream.rsplit("/", 1)[1]
            path = reads / (member if index % 2 else f"sample-{index:03}.fq.gz")
            body = mona_origin.payloads[upstream]
            relative = path.relative_to(root).as_posix()
            # Two records lack proof for different reasons: bytes differ, or the
            # acquisition table has only a historical checksum and no coordinates.
            if index == 298:
                body = bytes(reversed(body))
            if index >= 298:
                indeterminate.add(relative)
            else:
                public[relative] = row["run_accession"]
            path.write_bytes(body)
            data[relative] = (body, path.stat())
            coordinates = (
                ("ena", row["run_accession"], "ena_fastq", member)
                if index != 299
                else ("", "", "", "")
            )
            writer.writerow(
                (relative, *coordinates, md5(body, usedforsecurity=False).hexdigest())
            )

    command = (
        "adopt",
        root,
        "--metadata",
        metadata,
        "--format",
        "tsv",
        "--details",
        "--limit",
        300,
    )
    archived = tmp_path / "existing-inputs.mona.json"
    preview = invoke(mona_cli, *command)
    assert preview["summary"]["counts"] == {"public": 298, "local": 2}
    records = {record["path"]: record for record in preview["details"]["items"]}
    assert len(records) == 300 and set(records) == set(data)
    assert {
        key for key, record in records.items() if record["disposition"] == "local"
    } == indeterminate
    assert {records[key]["relation"] for key in public} == {
        "renamed",
        "distribution_match",
    }
    assert {records[key]["relation"] for key in indeterminate} == {
        "undetermined",
        "insufficient_metadata",
    }
    assert len(mona_origin.metadata_calls) == 299
    assert not mona_origin.body_calls
    assert (
        not (root / "mona.toml").exists() and not (root / "inputs.mona.json").exists()
    )
    remaining = invoke(mona_cli, *command, "--apply", "--snapshot", archived)
    assert remaining["summary"]["download_bytes"] == 0 and not mona_origin.body_calls
    adopted = snapshot(root)
    assert adopted == read_snapshot(archived)
    assert read_intent(root / "mona.toml").fingerprint == adopted.intent_fingerprint
    assert len(adopted.inputs) == len(adopted.requests) == 300
    assert {item.path for item in adopted.inputs} == set(data)
    for item in adopted.inputs:
        measured, before = data[item.path]
        path = root / item.path
        after = path.stat()
        assert path.read_bytes() == measured
        assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
        assert item.content == Content.from_bytes(measured)
        (source,) = item.sources
        assert (source.provider, source.accession) == (
            ("ena", public[item.path]) if item.path in public else ("local", None)
        )
    calls = mona_origin.metadata_calls.copy()
    project_cli(mona_cli, root)("verify", "--offline")
    assert mona_origin.metadata_calls == calls and not mona_origin.body_calls


def test_wf05_hpc_reads_pool_and_fetches_only_missing_inputs(
    tmp_path, mona_cli, mona_origin
):
    original = tmp_path / "local-analysis"
    local_state = cold_storage(tmp_path / "local-state", mona_origin)
    invoke(mona_cli, "init", original, storage=local_state)
    local = project_cli(mona_cli, original, storage=local_state)
    contents = {
        "reads/r1.fq": b"ACTG sequence",
        "reads/r2.fq": b"TGAC sequence",
        "refs/genome.fa": b">chr1\nACGT\n",
    }
    for path, payload in contents.items():
        mona_origin.payloads[f"/{path}"] = payload
        local("add", f"{mona_origin.url}/{path}", "--output", path)
    local("sync")
    fixed = snapshot(original)
    verify_files(original, fixed)
    assert not mona_cli.cache.root.exists()

    shared = tmp_path / "shared"
    shared.mkdir()
    pool_files = []
    for path in ("reads/r1.fq", "refs/genome.fa"):
        # The shared pool's filenames are independent of project placement.
        pooled = shared / (Content.from_bytes(contents[path]).sha256 + ".blob")
        shutil.copyfile(original / path, pooled)
        pooled.chmod(0o444)
        pool_files.append(pooled)
    invoke(mona_cli, "pool", "add", "lab", shared)
    preview = invoke(mona_cli, "pool", "update", "lab", *pool_files)
    assert preview["summary"]["files"] == 2 and not preview["summary"]["applied"]
    indexed = invoke(mona_cli, "pool", "update", "lab", *pool_files, "--apply")
    assert indexed["summary"]["applied"] is True
    info = invoke(mona_cli, "pool", "list")["details"]["items"][0]
    assert info["name"] == "lab"
    pool_paths = tuple(shared.rglob("*"))
    for path in sorted(pool_paths, key=lambda p: len(p.parts), reverse=True):
        if path not in pool_files:
            path.chmod(0o555 if path.is_dir() else 0o444)
    shared.chmod(0o555)
    before_pool = {path: path.read_bytes() for path in pool_paths if path.is_file()}
    try:
        hpc = tmp_path / "hpc-project"
        hpc.mkdir()
        for name in ("mona.toml", "inputs.mona.json"):
            shutil.copyfile(original / name, hpc / name)
        assert set(hpc.iterdir()) == {hpc / "mona.toml", hpc / "inputs.mona.json"}
        shutil.rmtree(original)
        login = project_cli(mona_cli, hpc)
        before = mona_origin.body_calls.copy()
        plan = login("plan")
        assert plan["summary"]["new_download_contents"] == 1
        assert plan["summary"]["new_download_bytes"] == len(contents["reads/r2.fq"])
        assert plan["summary"]["reusable_bytes"] == sum(
            len(payload) for path, payload in contents.items() if path != "reads/r2.fq"
        )
        assert mona_origin.body_calls == before
        # A login node acquires the missing bytes. Its cache is available to
        # the compute node even though the login node's placement is removed.
        staging = tmp_path / "login-placement"
        staged = login(
            "restore",
            hpc / "inputs.mona.json",
            "--path",
            "reads/r2.fq",
            "--target",
            staging,
            "--max-download-bytes",
            len(contents["reads/r2.fq"]),
        )
        assert staged["summary"]["received_bytes"] == len(contents["reads/r2.fq"])
        assert mona_origin.body_calls - before == Counter({"/reads/r2.fq": 1})
        shutil.rmtree(staging)
        before = mona_origin.body_calls.copy()
        metadata = mona_origin.metadata_calls.copy()
        used = login("sync", "--offline")
        assert used["summary"]["received_bytes"] == 0
        login("verify", "--offline")
        assert snapshot(hpc) == fixed
        verify_files(hpc, fixed)
        assert {item.path for item in fixed.inputs} == set(contents)
        assert (
            mona_origin.body_calls == before and mona_origin.metadata_calls == metadata
        )
        assert set(shared.rglob("*")) == set(pool_paths)
        assert all(path.read_bytes() == body for path, body in before_pool.items())
    finally:
        shared.chmod(0o755)
        for path in sorted(pool_paths, key=lambda p: len(p.parts)):
            if path.is_dir():
                path.chmod(0o755)
