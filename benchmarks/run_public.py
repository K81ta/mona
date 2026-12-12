"""Perform a bounded live catalog verification and separate standalone restore."""

import argparse
import hashlib
import json
import os
import platform
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

from fixtures import portable_trace

HERE = Path(__file__).resolve().parent


def run_experiment(item, root, source):
    env = {
        **os.environ,
        "PYTHONDONTWRITEBYTECODE": "1",
        "XDG_CACHE_HOME": str(root / "cache"),
        "XDG_CONFIG_HOME": str(root / "config"),
        "XDG_STATE_HOME": str(root / "state"),
    }
    python_flags = ["-I"] if source is None else []
    if source is not None:
        env["PYTHONPATH"] = str(source / "src")
    snapshot = root / item["snapshot"]
    destination = root / "restore"
    trace = []

    def mona(*args):
        start = time.perf_counter()
        completed = subprocess.run(
            [sys.executable, *python_flags, "-m", "mona", "--json", *map(str, args)],
            env=env, cwd=root, capture_output=True, text=True, check=False, timeout=180,
        )
        result = json.loads(completed.stdout)
        assert result["schema"] == "mona.cli/1"
        trace.append(portable_trace({
            "command": list(map(str, args)),
            "exit_code": completed.returncode,
            "wall_seconds": time.perf_counter() - start,
            "status": result["status"],
            "summary": result["summary"],
            "diagnostic_codes": [diagnostic["code"] for diagnostic in result["diagnostics"]],
        }, ((str(root), "$EXPERIMENT"),)))
        return completed.returncode == 0

    successful = mona("catalog", "snapshot", item["catalog_key"], snapshot)
    if not successful:
        return {"experiment": item["id"], "status": "failed", "commands": trace}
    definition = json.loads(snapshot.read_text())
    assert len(definition["inputs"]) == 1
    fixed = definition["inputs"][0]
    assert fixed["path"] == item["path"] and fixed["sources"][0]["url"] == item["source"]
    assert fixed["content"] == {"size": item["bytes"], "sha256": item["sha256"]}

    mona("verify-public", snapshot, "--max-download-bytes", item["bytes"])
    restored = mona("restore", snapshot, "--target", destination, "--no-cache", "--no-cache-write",
                    "--no-pools", "--max-download-bytes", item["bytes"], "--method", "copy")
    measured = None
    if restored:
        body = destination / item["path"]
        with body.open("rb") as stream:
            measured = {"sha256": hashlib.file_digest(stream, "sha256").hexdigest(), "bytes": body.stat().st_size}
        assert measured == {"sha256": item["sha256"], "bytes": item["bytes"]}
    success = all(row["exit_code"] == 0 for row in trace) and measured is not None
    return {
        "experiment": item["id"],
        "status": "verified" if success else "failed",
        "commands": trace,
        "independent_placement": measured,
        "dataset_id": definition["dataset_id"],
        "snapshot_id": definition["snapshot_id"],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=HERE.parent)
    parser.add_argument("--installed", action="store_true", help="Use mona from the chosen Python environment")
    parser.add_argument("--wheel", type=Path, help="Record the digest of the wheel already installed for this trial")
    parser.add_argument("--wheel-revision", help="Record the source commit used to build the installed wheel")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    experiments = json.loads((HERE / "public-experiments.json").read_text())["catalog_experiments"]
    record = {
        "recorded_at_utc": datetime.now(UTC).isoformat(),
        "mode": "installed" if args.installed else "source",
        "python": platform.python_version(),
        "revision": None if args.installed else subprocess.check_output(
            ["git", "-C", args.repo, "rev-parse", "HEAD"], text=True,
        ).strip(),
        "experiments": [],
    }
    if args.wheel_revision and not args.wheel:
        parser.error("--wheel-revision requires --wheel")
    if args.wheel:
        if not args.installed:
            parser.error("--wheel requires --installed")
        with args.wheel.open("rb") as stream:
            record["wheel"] = {
                "filename": args.wheel.name,
                "sha256": hashlib.file_digest(stream, "sha256").hexdigest(),
                "source_revision": args.wheel_revision,
            }
    for item in experiments:
        with tempfile.TemporaryDirectory(prefix="mona-public-") as directory:
            record["experiments"].append(run_experiment(item, Path(directory), None if args.installed else args.repo.resolve()))
    args.output.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return 0 if all(item["status"] == "verified" for item in record["experiments"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
