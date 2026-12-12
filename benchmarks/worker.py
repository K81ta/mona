"""Isolate the measured CLI process and collect process-local counters."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import resource
import socket
import subprocess
import sys
import time
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from origin import HOST


def proc_io():
    try:
        values = Path("/proc/self/io").read_text().splitlines()
    except OSError:
        return {}
    return {key: int(value) for row in values for key, value in [row.split(":")]}


def instrument_hashlib():
    """Count bytes passed to mona-owned hashlib calls across algorithms."""
    counts = Counter()

    class Hasher:
        def __init__(self, impl):
            self.impl = impl

        def __getattr__(self, name):
            return getattr(self.impl, name)

        def update(self, data):
            counts[self.impl.name] += memoryview(data).nbytes
            self.impl.update(data)

        def copy(self):
            return Hasher(self.impl.copy())

    def instrument(factory, offset):
        def measured(*args, **kwargs):
            impl = factory(*args, **kwargs)
            owner = sys._getframe(1).f_globals.get("__name__", "")
            if owner.startswith("mona."):
                data = args[offset] if len(args) > offset else kwargs.get("data", b"")
                counts[impl.name] += memoryview(data).nbytes
                return Hasher(impl)
            return impl

        return measured

    for name in ("new", "md5", "sha1", "sha256", "sha512"):
        setattr(hashlib, name, instrument(getattr(hashlib, name), int(name == "new")))
    return counts


def route_loopback(port):
    """Route only the reserved fixture name and exact listener to loopback."""
    getaddrinfo = socket.getaddrinfo

    def resolve(host, service, *args, **kwargs):
        if host in {HOST, "127.0.0.1"} and service == port:
            return getaddrinfo("127.0.0.1", service, *args, **kwargs)
        raise OSError("Benchmark remote access is restricted to its fixture server")

    socket.getaddrinfo = resolve
    try:
        from mona.storage import transport
    except ModuleNotFoundError as exc:
        if exc.name != "mona.storage":
            raise
    else:
        def resolve_transfer(url, *, local_origin=None):
            if url.host != HOST or url.port != port or url.scheme != "http":
                raise OSError("Unexpected benchmark transfer origin")
            return ("127.0.0.1",)

        if hasattr(transport, "_addresses"):
            transport._addresses = resolve_transfer
        else:
            from mona import transport as shared_transport

            shared_transport.resolve_addresses = resolve_transfer


def commands(plan):
    from mona.cli import main

    summaries = []
    for command in plan["commands"]:
        output = io.StringIO()
        diagnostics = io.StringIO()
        args = command["args"]
        tool = plan["tool"]
        if tool == "mona":
            args = ["--json", *args]
        with redirect_stdout(output), redirect_stderr(diagnostics):
            exit_code = main(args)
        stderr = diagnostics.getvalue()
        stdout = output.getvalue()
        if tool == "mona":
            result = json.loads(stdout)
            assert result["schema"] == "mona.cli/1"
            expected = command.get("status", "success")
            assert result["status"] == expected, (args, exit_code, result)
            assert (exit_code == 0) == (expected == "success"), (args, exit_code, result)
            summaries.append({
                "operation": args[1:],
                "exit_code": exit_code,
                "status": result["status"],
                "summary": result["summary"],
                "diagnostic_codes": sorted({item["code"] for item in result["diagnostics"]}),
            })
        else:
            assert exit_code == command.get("exit_code", 0), (args, exit_code, stdout, stderr)
            entry = {"operation": args, "exit_code": exit_code}
            if command.get("result_status"):
                details = list(csv.DictReader(stdout.splitlines(), delimiter="\t"))
                assert len(details) == 1 and details[0]["status"] == command["result_status"], details
                entry["status"] = details[0]["status"]
            summaries.append(entry)
    return {"commands": summaries}


def peak_rss():
    # Linux getrusage can retain the inherited peak from before exec.
    # VmHWM measures the current executable's resident high-water mark.
    if sys.platform.startswith("linux"):
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("VmHWM:"):
                return int(line.split()[1]) * 1024
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return rss if sys.platform == "darwin" else rss * 1024


def counters_since(io_before, time_before, cpu_before, hashes):
    wall = time.perf_counter() - time_before
    cpu = time.process_time() - cpu_before
    io_after = proc_io()
    return {
        "wall_seconds": wall,
        "cpu_seconds": cpu,
        "process_io": {key: io_after[key] - amount for key, amount in io_before.items()},
        "peak_rss_bytes": peak_rss(),
        "hash_bytes_by_algorithm": dict(hashes),
    }


def identity(plan, hashes):
    from scenarios import identity_fixture, identity_requests

    from mona.core.identity import dataset_id
    from mona.core.snapshot import Snapshot, dumps_snapshot

    inputs, bindings, fingerprint = identity_fixture(plan["inputs"], plan["bindings"])
    snapshot = Snapshot(inputs, identity_requests(inputs), fingerprint, bindings=bindings)
    assert "dataset_id" not in snapshot.__dict__ and "snapshot_id" not in snapshot.__dict__
    algorithm = plan["identity"]
    if algorithm == "snapshot_after_dataset":
        _ = snapshot.dataset_id
    hashes.clear()
    rss_before = peak_rss()
    io_before = proc_io()
    start = time.perf_counter()
    cpu = time.process_time()
    value = dataset_id(inputs, bindings) if algorithm == "dataset" else snapshot.snapshot_id
    result = counters_since(io_before, start, cpu, hashes)
    return {
        "identity_id": value,
        "rss_high_water_before_identity_bytes": rss_before,
        "serialized_snapshot_bytes": len(dumps_snapshot(snapshot)),
        **result,
    }


def main():
    plan = json.load(sys.stdin)
    counts = instrument_hashlib()
    if plan.get("port") is not None and plan["tool"] != "curl-sha256sum":
        route_loopback(plan["port"])
    if "identity" in plan:
        result = identity(plan, counts)
    else:
        io_before = proc_io()
        start = time.perf_counter()
        cpu = time.process_time()
        if plan["tool"] == "curl-sha256sum":
            operation = plan["commands"][0]["args"]
            subprocess.run(operation, check=True, capture_output=True)
            result = {"commands": [{"operation": operation, "exit_code": 0}]}
        else:
            result = commands(plan)
        result.update(counters_since(io_before, start, cpu, counts))
    if plan["tool"] == "curl-sha256sum":
        children = resource.getrusage(resource.RUSAGE_CHILDREN)
        result["cpu_seconds"] += children.ru_utime + children.ru_stime
        peak_child = children.ru_maxrss if sys.platform == "darwin" else children.ru_maxrss * 1024
        result["peak_rss_bytes"] = max(result["peak_rss_bytes"], peak_child)
    if plan.get("verify_origin"):
        result["product_module_path"] = str(Path(sys.modules["mona"].__file__).resolve())
    print(json.dumps(result))


if __name__ == "__main__":
    main()
