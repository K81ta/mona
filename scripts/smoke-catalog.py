"""Restore and independently verify the installed public catalog with bounded transfers."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from datetime import UTC, datetime
from pathlib import Path

MAX_TOTAL_BYTES = 1024 * 1024
COMMAND_TIMEOUT_SECONDS = 120


def invoke(executable, workspace, env, *args):
    result = subprocess.run(
        [executable, "--json", *args],
        cwd=workspace,
        env=env,
        timeout=COMMAND_TIMEOUT_SECONDS,
        capture_output=True,
        text=True,
        check=False,
    )
    envelope = json.loads(result.stdout)
    if envelope.get("schema") != "mona.cli/1":
        raise ValueError("Unexpected CLI output schema")
    return result.returncode, envelope


def successful(envelope, status, operation):
    if status != 0 or envelope["status"] != "success":
        diagnostics = [item["code"] for item in envelope["diagnostics"]]
        raise ValueError(
            f"{operation} failed with status {envelope['status']} and diagnostics {diagnostics}"
        )


def check_materialized_files(snapshot, target):
    for item in snapshot["inputs"]:
        body = (target / item["path"]).read_bytes()
        content = item["content"]
        if (
            len(body) != content["size"]
            or hashlib.sha256(body).hexdigest() != content["sha256"]
        ):
            raise ValueError(
                f"Restored file differs from its Content pin: {item['path']}"
            )


def smoke(executable, work, env):
    checked_at = datetime.now(UTC).isoformat(timespec="seconds")
    status, version = invoke(executable, work, env, "--version")
    successful(version, status, "version")
    status, listing = invoke(executable, work, env, "catalog", "list", "--details")
    successful(listing, status, "catalog list")
    detail = listing["details"]
    entries = detail["items"]
    if detail["next_cursor"] is not None or not entries:
        raise ValueError(
            "Smoke run requires a nonempty catalog that fits on one CLI page"
        )

    expected = sum(entry["size_bytes"] for entry in entries)
    if not 0 < expected * 2 <= MAX_TOTAL_BYTES:
        raise ValueError(
            f"Catalog exceeds the smoke test limit of {MAX_TOTAL_BYTES} bytes"
        )

    total_restore = 0
    total_public = 0
    for index, entry in enumerate(entries):
        key = entry["key"]
        case = work / str(index)
        case.mkdir()
        target = case / "restored"
        target.mkdir()
        snapshot_file = case / "catalog.mona.json"
        status, saved = invoke(
            executable, case, env, "catalog", "snapshot", key, str(snapshot_file)
        )
        successful(saved, status, f"catalog snapshot {key}")
        definition = json.loads(snapshot_file.read_text(encoding="utf-8"))
        size = entry["size_bytes"]
        limits = ("--max-download-bytes", str(size), "--concurrency", "1")
        for operation in ("restore", "verify-public"):
            args = (
                (
                    "--target",
                    str(target),
                    "--no-cache",
                    "--no-cache-write",
                    "--no-pools",
                )
                if operation == "restore"
                else ()
            )
            status, outcome = invoke(
                executable, case, env, operation, str(snapshot_file), *limits, *args
            )
            received = outcome["summary"].get("received_bytes")
            verified = False
            try:
                successful(outcome, status, f"{operation} {key}")
                if received != size:
                    raise ValueError(
                        f"{operation} {key} received {received} bytes, expected {size}"
                    )
                if operation == "restore":
                    check_materialized_files(definition, target)
                    total_restore += received
                else:
                    if outcome["summary"]["publicly_restored"] is not True:
                        raise ValueError(
                            f"Independent public restoration of {key} was incomplete"
                        )
                    total_public += received
                verified = True
            finally:
                print(
                    json.dumps(
                        {
                            "key": key,
                            "snapshot_id": definition["snapshot_id"],
                            "operation": operation,
                            "limit_bytes": size,
                            "received_bytes": received,
                            "status": outcome["status"],
                            "sha256_verified": verified,
                        }
                    ),
                    flush=True,
                )
    print(
        json.dumps(
            {
                "checked_at": checked_at,
                "product_version": version["summary"]["version"],
                "entries": len(entries),
                "global_limit_bytes": MAX_TOTAL_BYTES,
                "restore_bytes": total_restore,
                "verify_public_bytes": total_public,
                "total_received_bytes": total_restore + total_public,
            }
        )
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mona", default="mona", help="path to the installed mona CLI")
    args = parser.parse_args()
    executable = shutil.which(args.mona)
    if executable is None:
        parser.error("the mona CLI was not found")
    executable = str(Path(executable).resolve())
    with tempfile.TemporaryDirectory(prefix="mona-catalog-smoke-") as directory:
        work = Path(directory)
        env = {
            **os.environ,
            "XDG_CACHE_HOME": str(work / "cache"),
            "XDG_CONFIG_HOME": str(work / "config"),
            "XDG_DATA_HOME": str(work / "data"),
            "XDG_STATE_HOME": str(work / "state"),
            "TMPDIR": str(work),
        }
        try:
            smoke(executable, work, env)
        except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
            parser.exit(1, f"Catalog smoke test failed: {exc}\n")


if __name__ == "__main__":
    main()
