"""Verify the benchmark's independent data and measurement contracts."""

import csv
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import mona

ROOT = Path(__file__).resolve().parents[2]
BENCH = ROOT / "benchmarks"


def test_generator_emits_measurable_manifest(tmp_path):
    directory = tmp_path / "generated"
    subprocess.run(
        [sys.executable, BENCH / "fixtures.py", directory, "--files", "3", "--bytes", "1024"],
        check=True,
    )
    files = json.loads((directory / "files.json").read_text())
    assert [row["name"] for row in files] == [f"input-{index:05d}.bin" for index in range(3)]
    for row in files:
        path = directory / "data" / row["name"]
        assert len(path.read_bytes()) == row["size"] == 1024
        assert hashlib.sha256(path.read_bytes()).hexdigest() == row["sha256"]
    assert len({row["sha256"] for row in files}) == 3


def test_synthetic_cold_and_warm_origin_counters(tmp_path, monkeypatch):
    output = tmp_path / "results"
    product_path = Path(mona.__file__).resolve()
    source_path = (ROOT / "src").resolve()
    testing_source = product_path.is_relative_to(source_path)
    mode = ["--source-tree", source_path] if testing_source else ["--installed"]
    # Prove the benchmark runner and worker ignore the caller's site overrides.
    unexpected = tmp_path / "unexpected"
    (unexpected / "mona").mkdir(parents=True)
    (unexpected / "mona" / "__init__.py").write_text('raise RuntimeError("unexpected mona package")')
    monkeypatch.setenv("PYTHONPATH", str(unexpected))
    subprocess.run(
        [
            sys.executable, BENCH / "run.py", *mode, "--work-root", tmp_path, "--output", output,
            "--repetitions", "1", "--files", "20", "--file-bytes", "4096", "--staged-files", "1",
            "--cases", "BM-01", "BM-02", "BM-08",
        ],
        check=True,
    )
    environment = json.loads((output / "environment.json").read_text())
    assert environment["revision"] is None and environment["baseline_revision"] is None
    assert environment["source_mode"] == ("source tree" if testing_source else "installed interpreter")
    assert environment["product_module_path"] == "mona/__init__.py"
    document = json.loads((output / "measurements.json").read_text())
    assert document["schema"] == "mona.benchmark/1"
    capture = next(row for row in document["measurements"] if row["benchmark"] == "BM-08")
    first = capture["commands"][0]
    assert "$CASE/analysis-0.mona.json" in first["operation"]
    assert first["summary"]["output"] == "$CASE/analysis-0.mona.json"
    assert first["summary"]["target"] == "$CASE/analysis-0.data"
    assert first["summary"]["listing"] == "$CASE/analysis-0.listing/normalized.json"
    assert str(tmp_path) not in json.dumps(document)
    assert str(product_path) not in json.dumps(environment)
    rows = {row["benchmark"]: row for row in document["measurements"]
            if row["stage"] == "init_add_sync"}
    assert (rows["BM-01"]["network_payload_bytes"], rows["BM-01"]["verified_files"]) == (81920, 20)
    assert (rows["BM-02"]["network_payload_bytes"], rows["BM-02"]["verified_files"]) == (0, 20)
    assert rows["BM-01"]["body_requests"] == 20 and rows["BM-02"]["body_requests"] == 0
    assert all(row["metadata_requests"] > 0 for row in rows.values())
    assert sum(row.get("content_mismatch_detected", False) for row in document["measurements"]) == 2
    with (output / "measurements.csv").open() as stream:
        flat = list(csv.DictReader(stream))
    assert len(flat) == len(document["measurements"])
    assert int(flat[0]["hash_input_bytes"]) > int(flat[0]["network_payload_bytes"])


def test_public_definition_matches_catalog_and_agent_tasks_have_metrics():
    record = json.loads((BENCH / "public-experiments.json").read_text())
    for experiment in record["catalog_experiments"]:
        catalog = json.loads((ROOT / "catalog" / experiment["snapshot"]).read_text())
        assert len(catalog["inputs"]) == 1
        item = catalog["inputs"][0]
        assert (item["path"], item["sources"][0]["url"]) == (experiment["path"], experiment["source"])
        assert item["content"] == {"size": experiment["bytes"], "sha256": experiment["sha256"]}
    agent = json.loads((BENCH / "agent-tasks.json").read_text())
    assert [task["id"] for task in agent["tasks"]] == [f"AE-{i:02d}" for i in range(1, 8)]
    assert len(agent["metrics"]) == 7
