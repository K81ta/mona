"""CLI acceptance tests for authoring, verifying, and restoring one file per input."""

import gzip
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tomllib
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.util import find_spec
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import pytest

R1 = "fastq/sample_R1.fastq.gz"
R2 = "fastq/sample_R2.fastq.gz"
PROJECT_FILES = ("mona.toml", "mona.lock")
SCHEMA_VERSION = 4

# Invoke the same entry point as the installed script. Block external network and
# subprocesses. The ENA override redirects the catalog and sends normalized
# HTTPS member requests to the same HTTP fixture. Offline commands cannot
# connect even to the fixture server.
ENTRY_POINT = """
import socket
import subprocess
import sys

offline = sys.argv.pop(1) == 'offline'
ena_url = sys.argv.pop(1)
connect = socket.socket.connect
connect_ex = socket.socket.connect_ex
getaddrinfo = socket.getaddrinfo

def require_loopback(host):
    if offline or host != '127.0.0.1':
        raise AssertionError(f'unexpected network call to {host!r}')

def loopback_connect(self, address):
    require_loopback(address[0])
    return connect(self, address)

def loopback_connect_ex(self, address):
    require_loopback(address[0])
    return connect_ex(self, address)

def loopback_getaddrinfo(host, *args, **kwargs):
    require_loopback(host)
    return getaddrinfo(host, *args, **kwargs)

def no_subprocess(*args, **kwargs):
    raise AssertionError('unexpected CLI subprocess')

socket.socket.connect = loopback_connect
socket.socket.connect_ex = loopback_connect_ex
socket.getaddrinfo = loopback_getaddrinfo
subprocess.Popen = no_subprocess

if ena_url:
    import httpx

    from mona.providers import reads

    endpoint = httpx.URL(ena_url)
    assert endpoint.scheme == 'http' and endpoint.host == '127.0.0.1' and endpoint.port is not None
    reads.ENA = ena_url
    send = httpx.Client.send

    def send_to_loopback(self, request, *args, **kwargs):
        url = request.url
        if (url.scheme, url.host, url.port) == ('https', endpoint.host, endpoint.port):
            request.url = url.copy_with(scheme='http')
        return send(self, request, *args, **kwargs)

    httpx.Client.send = send_to_loopback

from mona.cli import main
raise SystemExit(main())
"""


@pytest.fixture
def mona():
    env = dict(
        os.environ,
        NO_PROXY="127.0.0.1",
        no_proxy="127.0.0.1",
    )
    python = [sys.executable]
    if sys.flags.isolated:
        # The wheel job uses isolated Python. Do not inject the checkout.
        python.append("-I")
    else:
        # Match the package selected by the test interpreter when running from source.
        env["PYTHONPATH"] = str(Path(find_spec("mona").origin).resolve().parents[1])

    def run(project, *args, ok=True, offline=False, ena_url=""):
        result = subprocess.run(
            [*python, "-c", ENTRY_POINT, "offline" if offline else "loopback", ena_url, *args],
            cwd=project,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=False,
        )
        assert "Traceback" not in result.stderr, (args, result.stdout, result.stderr)
        assert (result.returncode == 0 if ok else result.returncode > 0), (
            args, result.returncode, result.stdout, result.stderr,
        )
        return result.stdout + result.stderr

    return run


@pytest.fixture
def archive():
    routes = {}
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            requests.append((url.path, parse_qs(url.query)))
            if url.path not in routes:
                self.send_error(404)
                return
            body = routes[url.path]
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", routes, requests
        finally:
            server.shutdown()
            thread.join()


def _sha256(payload):
    return hashlib.sha256(payload).hexdigest()


def _record(source, payload):
    return {"source": source, "size_bytes": len(payload), "sha256": _sha256(payload)}


def _lock(project):
    return json.loads((project / "mona.lock").read_bytes())


def _manifest(project):
    return tomllib.loads((project / "mona.toml").read_text(encoding="utf-8"))


def _write_manifest(project, entries):
    def entry(out, source):
        fields = ", ".join(f"{key} = {json.dumps(value)}" for key, value in source.items())
        return f"[[input]]\nout = {json.dumps(out)}\nsource = {{ {fields} }}\n"

    content = f"version = {SCHEMA_VERSION}\n\n" + "\n".join(entry(*pair) for pair in entries)
    (project / "mona.toml").write_text(content, encoding="utf-8")


def _snapshot(project, *paths):
    files = (project / path for path in paths) if paths else project.rglob("*")
    snapshot = {}
    for path in files:
        info = path.stat()
        snapshot[path.relative_to(project).as_posix()] = (
            None if path.is_dir() else path.read_bytes(),
            info.st_ino,
            info.st_mtime_ns,
        )
    return snapshot


def _put(project, out, payload):
    path = project / out
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)


def test_author_verifies_exact_read_members_then_reader_restores(tmp_path, mona, archive):
    base, routes, requests = archive
    author = tmp_path / "author"
    author.mkdir()
    run = "SRR1039508"
    fastq = {path: f"@sample/{mate}\nACTG\n+\nIIII\n".encode() for mate, path in enumerate((R1, R2), 1)}
    original = {path: gzip.compress(payload, mtime=0) for path, payload in fastq.items()}
    sources = {
        path: {
            "kind": "reads",
            "archive": "ena",
            "run": run,
            "format": "ena_fastq",
            "member": f"{run}_{mate}.fastq.gz",
        }
        for mate, path in enumerate((R1, R2), 1)
    }
    for path, payload in original.items():
        _put(author, path, payload)

    mona(author, "add", "local", R1, R2, offline=True)
    assert _manifest(author) == {
        "version": SCHEMA_VERSION,
        "input": [
            {"out": R1, "source": {"kind": "local"}},
            {"out": R2, "source": {"kind": "local"}},
        ],
    }
    assert not (author / "mona.lock").exists()

    _write_manifest(author, sources.items())
    mona(author, "lock", offline=True)
    assert _lock(author) == {
        "lock_version": SCHEMA_VERSION,
        "files": {path: _record(sources[path], payload) for path, payload in original.items()},
    }
    assert not requests

    ena_report = "/ena-report"
    ena_url = base + ena_report
    route = {path: "/published/" + source["member"] for path, source in sources.items()}
    for path, payload in original.items():
        routes[route[path]] = payload

    def publish_report(*paths):
        routes[ena_report] = json.dumps([{
            "run_accession": run,
            "fastq_ftp": ";".join(base + path for path in paths),
            "fastq_md5": ";".join(hashlib.md5(routes[path]).hexdigest() for path in paths),
            "fastq_bytes": ";".join(str(len(routes[path])) for path in paths),
        }]).encode()

    def assert_exact_transfers(*paths):
        assert Counter(path for path, _ in requests if path != ena_report) == Counter(paths)
        queries = [query for path, query in requests if path == ena_report]
        assert queries and all(query.get("accession") == [run] for query in queries)
        requests.clear()

    verify = ("install", "--verify-source", "--only", R1, "--only", R2)
    author_before = _snapshot(author)
    publish_report(route[R1], route[R2])
    mona(author, *verify, ena_url=ena_url)
    assert_exact_transfers(route[R1], route[R2])
    assert _snapshot(author) == author_before

    recompressed = gzip.compress(fastq[R2], compresslevel=0, mtime=1)
    assert gzip.decompress(recompressed) == gzip.decompress(original[R2])
    assert recompressed != original[R2]
    routes[route[R2]] = recompressed
    publish_report(route[R1], route[R2])
    mismatch = mona(author, *verify, ok=False, ena_url=ena_url)
    assert R2 in mismatch
    for expected in ("expected", "measured", str(len(original[R2])), str(len(recompressed)),
                     _sha256(original[R2]), _sha256(recompressed)):
        assert expected in mismatch.lower()
    assert_exact_transfers(route[R1], route[R2])
    assert _snapshot(author) == author_before

    reader = tmp_path / "reader"
    reader.mkdir()
    for filename in PROJECT_FILES:
        shutil.copy2(author / filename, reader / filename)
    assert {path.name for path in reader.iterdir()} == set(PROJECT_FILES)
    assert _manifest(reader)["version"] == _lock(reader)["lock_version"] == SCHEMA_VERSION
    reader_before = _snapshot(reader, *PROJECT_FILES)
    assert R2 in mona(reader, "install", ok=False, ena_url=ena_url)
    assert not (reader / R2).exists()
    assert _snapshot(reader, *PROJECT_FILES) == reader_before
    (reader / R1).unlink(missing_ok=True)
    requests.clear()

    del routes[route[R2]]
    unavailable = mona(author, "install", "--verify-source", "--only", R2, ok=False, ena_url=ena_url)
    assert R2 in unavailable and "retrieval failed" in unavailable.lower()
    assert_exact_transfers(route[R2])
    assert _snapshot(author) == author_before

    # A newer upstream report can reorder the mates and advertise extra files.
    # Restoration still requests only the exact members named in the lock.
    routes[route[R2]] = original[R2]
    extra = f"/published/{run}_unpaired.fastq.gz"
    routes[extra] = gzip.compress(b"@extra\nA\n+\nI\n", mtime=0)
    publish_report(extra, route[R2], route[R1])
    mona(reader, "install", ena_url=ena_url)
    assert_exact_transfers(route[R1], route[R2])
    assert _snapshot(reader, *PROJECT_FILES) == reader_before
    assert _snapshot(author) == author_before
    assert {path.relative_to(reader).as_posix() for path in reader.rglob("*") if path.is_file()} == {
        *PROJECT_FILES, R1, R2,
    }
    for out, original_bytes in original.items():
        restored = (reader / out).read_bytes()
        assert restored == original_bytes
        assert len(restored) == _lock(reader)["files"][out]["size_bytes"]
        assert _sha256(restored) == _lock(reader)["files"][out]["sha256"]

    # Check reads only the lock and the installed files.
    (reader / "mona.toml").unlink()
    offline_before = _snapshot(reader)
    checked = mona(reader, "check", offline=True)
    assert f"{R1}\tok" in checked and f"{R2}\tok" in checked
    assert _snapshot(reader) == offline_before
    assert not requests


def test_mixed_install_and_stale_source_override(tmp_path, mona, archive):
    base, routes, requests = archive
    project = tmp_path / "project"
    project.mkdir()
    # B sorts before A so a transfer loop cannot place B before checking A.
    a, b = "raw/z-first.dat", "raw/a-second.dat"
    original_path, updated_path, new_path = "/a-v1.dat", "/a-v2.dat", "/b.dat"
    routes.update({original_path: b"original A", updated_path: b"replacement A", new_path: b"new B"})
    a_source = {
        "kind": "url", "url": base + original_path,
        "checksum": "sha256:" + _sha256(routes[original_path]),
    }
    b_source = {"kind": "url", "url": base + new_path}
    _write_manifest(project, [(a, a_source)])
    _put(project, a, routes[original_path])
    mona(project, "lock", offline=True)
    lock_before = _snapshot(project, "mona.lock")

    # Reordering source fields and adding comments does not stale the lock.
    _write_manifest(project, [(a, dict(reversed(list(a_source.items()))))])
    with (project / "mona.toml").open("a", encoding="utf-8") as manifest:
        manifest.write("# A is already recorded\n")
    mona(project, "add", "url", b_source["url"], "--out", b, offline=True)
    assert _snapshot(project, "mona.lock") == lock_before
    mixed_before = _snapshot(project, *PROJECT_FILES)
    a_before = _snapshot(project, a)
    mixed = mona(project, "install")
    assert b in mixed and "no locked digest" in mixed.lower()
    assert requests == [(new_path, {})]
    assert _snapshot(project, *PROJECT_FILES) == mixed_before
    assert _snapshot(project, a) == a_before
    assert (project / b).read_bytes() == routes[new_path]

    # A conflicting file is preserved, even when it is the same size as the lock.
    _put(project, a, b"x" * len(routes[original_path]))
    (project / b).unlink()
    conflict_before = _snapshot(project, a, *PROJECT_FILES)
    assert a in mona(project, "install", ok=False)
    assert _snapshot(project, a, *PROJECT_FILES) == conflict_before

    requests.clear()
    (project / a).unlink()
    (project / b).unlink(missing_ok=True)
    changed = {
        "kind": "url",
        "url": base + updated_path,
        "checksum": "sha256:" + _sha256(routes[updated_path]),
    }
    _write_manifest(project, [(b, b_source), (a, changed)])
    stale_before = _snapshot(project)
    stale = mona(project, "install", ok=False, offline=True)
    assert a in stale and "url" in stale and "checksum" in stale
    assert a_source["url"] in stale and changed["url"] in stale
    rejected = mona(project, "install", "--verify-source", "--only", a, "--only", b, ok=False, offline=True)
    assert a in rejected and b in rejected and "no locked digest" in rejected
    assert not requests
    assert _snapshot(project) == stale_before

    mona(project, "install", "--from-manifest", a)
    assert requests == [(updated_path, {})]
    assert (project / a).read_bytes() == routes[updated_path]
    assert not (project / b).exists()
    assert _snapshot(project, *PROJECT_FILES) == {
        path: stale_before[path] for path in PROJECT_FILES
    }
    assert a in mona(project, "install", ok=False, offline=True)

    _put(project, b, routes[new_path])
    mona(project, "lock", offline=True)
    assert _lock(project) == {
        "lock_version": SCHEMA_VERSION,
        "files": {
            b: _record(b_source, routes[new_path]),
            a: _record(changed, routes[updated_path]),
        },
    }
    _write_manifest(project, [(a, changed)])
    removed_before = _snapshot(project)
    assert b in mona(project, "install", ok=False, offline=True)
    assert _snapshot(project) == removed_before
    mona(project, "lock", offline=True)
    assert set(_lock(project)["files"]) == {a}
    assert _snapshot(project, b)[b] == removed_before[b]


def test_url_recipe_checksum_is_separate_from_measured_lock_digest(tmp_path, mona, archive):
    base, routes, requests = archive
    project = tmp_path / "project"
    project.mkdir()
    out, path = "raw/file.dat", "/file"
    payload = b"expected bytes"
    checksum = "md5:" + hashlib.md5(payload).hexdigest()
    url = base + path
    mona(project, "add", "url", url, "--out", out, "--checksum", checksum, offline=True)
    declaration = _snapshot(project, "mona.toml")
    assert not (project / "mona.lock").exists()

    routes[path] = b"unexpected bytes"
    failed = mona(project, "install", ok=False)
    assert out in failed and checksum in failed
    assert requests == [(path, {})]
    assert {p.relative_to(project).as_posix() for p in project.rglob("*") if p.is_file()} == {"mona.toml"}
    assert _snapshot(project, "mona.toml") == declaration

    routes[path] = payload
    mona(project, "install")
    assert (project / out).read_bytes() == payload
    assert not (project / "mona.lock").exists()
    mona(project, "lock", offline=True)
    assert _lock(project) == {
        "lock_version": SCHEMA_VERSION,
        "files": {out: _record({"kind": "url", "url": url, "checksum": checksum}, payload)},
    }

    # With identical URL and output path, changing only the transfer checksum
    # still changes the recipe. No transfer or file replacement may occur.
    _write_manifest(project, [(out, {"kind": "url", "url": url, "checksum": "md5:" + "0" * 32})])
    snapshot = _snapshot(project)
    stale = mona(project, "install", ok=False, offline=True)
    assert out in stale and "checksum" in stale
    assert _snapshot(project) == snapshot


def test_local_relock_is_complete_sorted_and_offline(tmp_path, mona):
    paths = {R1: b"left", R2: b"right"}
    for out, payload in paths.items():
        _put(tmp_path, out, payload)
    mona(tmp_path, "add", "local", R2, R1, offline=True)
    mona(tmp_path, "lock", offline=True)
    locked = _snapshot(tmp_path, "mona.lock")
    lock_bytes = locked["mona.lock"][0]
    lock = _lock(tmp_path)
    assert lock == {
        "lock_version": SCHEMA_VERSION,
        "files": {out: _record({"kind": "local"}, payload) for out, payload in paths.items()},
    }
    assert list(lock) == ["lock_version", "files"]
    assert list(lock["files"]) == [R1, R2]
    local = mona(tmp_path, "install", "--verify-source", "--only", R1, ok=False, offline=True)
    assert R1 in local and "no remote source" in local

    # Missing one input cannot commit a partial snapshot for the other.
    _put(tmp_path, R1, b"LEFT")
    (tmp_path / R2).unlink()
    checked = mona(tmp_path, "check", ok=False, offline=True)
    assert f"{R1}\tmismatch" in checked and f"{R2}\tmissing" in checked
    assert R2 in mona(tmp_path, "lock", ok=False, offline=True)
    assert _snapshot(tmp_path, "mona.lock") == locked

    _put(tmp_path, R1, paths[R1])
    (tmp_path / R2).mkdir()
    assert f"{R2}\tunreadable" in mona(tmp_path, "check", ok=False, offline=True)
    selected = mona(tmp_path, "check", "--only", R1, offline=True)
    assert f"{R1}\tok" in selected and R2 not in selected
    (tmp_path / R2).rmdir()
    _put(tmp_path, R2, paths[R2])
    entries = [(out, {"kind": "local"}) for out in paths]
    for order in (entries, list(reversed(entries))):
        _write_manifest(tmp_path, order)
        mona(tmp_path, "lock", offline=True)
        assert (tmp_path / "mona.lock").read_bytes() == lock_bytes


def test_add_local_conflict_does_not_write_any_of_the_batch(tmp_path, mona):
    for out in (R1, R2):
        _put(tmp_path, out, b"local bytes")
    mona(tmp_path, "add", "url", "http://127.0.0.1/occupied", "--out", R2, offline=True)
    before = _snapshot(tmp_path)
    assert R2 in mona(tmp_path, "add", "local", R1, R2, ok=False, offline=True)
    assert _snapshot(tmp_path) == before
