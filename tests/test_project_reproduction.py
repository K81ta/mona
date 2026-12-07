"""CLI acceptance tests for authoring, verifying, and restoring one file per input."""

import csv
import gzip
import hashlib
import json
import os
import re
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
SCHEMA_VERSION = 6

# Invoke the same entry point as the installed script. Block external network and
# subprocesses. The ENA override redirects the catalog and sends normalized
# HTTPS member requests to the same HTTP fixture. Offline commands cannot
# connect even to the fixture server.
ENTRY_POINT = """
import json
import os
import socket
import subprocess
import sys

offline = sys.argv.pop(1) == 'offline'
ena_url = sys.argv.pop(1)
forbidden_names = {os.path.basename(path) for path in json.loads(sys.argv.pop(1))}
connect = socket.socket.connect
connect_ex = socket.socket.connect_ex
getaddrinfo = socket.getaddrinfo

def reject(action):
    print(f'CLI guard rejected {action}', file=sys.stderr)
    raise AssertionError(action)

def require_loopback(host):
    if offline or host != '127.0.0.1':
        reject(f'network call to {host!r}')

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
    reject('subprocess')

def guard_open(event, args):
    if event == 'open' and isinstance(args[0], (str, bytes)):
        # os.open with a directory FD reports just the basename.
        name = os.path.basename(os.fsdecode(args[0]))
        if name in forbidden_names:
            reject(f'open of {args[0]!r}')

socket.socket.connect = loopback_connect
socket.socket.connect_ex = loopback_connect_ex
socket.getaddrinfo = loopback_getaddrinfo
subprocess.Popen = no_subprocess
sys.addaudithook(guard_open)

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

    def run(project, *args, code=0, offline=False, ena_url="", forbid_open=()):
        result = subprocess.run(
            [
                *python, "-c", ENTRY_POINT, "offline" if offline else "loopback", ena_url,
                json.dumps(forbid_open), *args,
            ],
            cwd=project,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=False,
        )
        assert "CLI guard rejected" not in result.stderr, (args, result.stdout, result.stderr)
        assert "Traceback" not in result.stderr, (args, result.stdout, result.stderr)
        assert result.returncode == code, (
            args, result.returncode, result.stdout, result.stderr,
        )
        return result

    return run


class HTTPFixture:
    def __init__(self, base):
        self.base = base
        self.routes = {}
        self.requests = []

    @property
    def counts(self):
        return Counter(path for _, path, _ in self.requests)


@pytest.fixture
def http_server():
    class Handler(BaseHTTPRequestHandler):
        def parse_request(self):
            if not super().parse_request():
                return False
            url = urlsplit(self.path)
            fixture.requests.append((self.command, url.path, parse_qs(url.query)))
            return True

        def do_GET(self):
            url = urlsplit(self.path)
            if url.path not in fixture.routes:
                self.send_error(404)
                return
            body = fixture.routes[url.path]
            if callable(body):
                body = body()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        fixture = HTTPFixture(f"http://127.0.0.1:{server.server_port}")
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            yield fixture
        finally:
            server.shutdown()
            thread.join()


def _sha256(payload):
    return hashlib.sha256(payload).hexdigest()


def _record(payload):
    return {"size_bytes": len(payload), "sha256": _sha256(payload)}


def _lock(project):
    return json.loads((project / "mona.lock").read_bytes())


def _manifest(project):
    return tomllib.loads((project / "mona.toml").read_text(encoding="utf-8"))


def _write_manifest(project, entries, *, expanded=False):
    def entry(out, source):
        header = f"[[input]]\nout = {json.dumps(out)}\n"
        fields = [f"{key} = {json.dumps(value)}" for key, value in source.items()]
        if expanded:
            return header + "[input.source]\n" + "\n".join(fields) + "\n"
        return header + "source = { " + ", ".join(fields) + " }\n"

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


def _statuses(result):
    return [(row["out"], row["status"]) for row in csv.DictReader(result.stdout.splitlines(), delimiter="\t")]


def _url(url, **fields):
    return {"kind": "url", "url": url, **fields}


@pytest.mark.parametrize("difference", ["unlocked", "removed"])
def test_restore_preflights_exactly_the_requested_scope(tmp_path, mona, http_server, difference):
    payloads = {"a": b"locked a", "b": b"locked b"}
    sources = {out: _url(http_server.base + "/" + out) for out in payloads}
    http_server.routes.update({"/" + out: payload for out, payload in payloads.items()})
    locked_outputs = ("a",) if difference == "unlocked" else ("a", "b")
    for out in locked_outputs:
        mona(tmp_path, "add", "url", sources[out]["url"], "--out", out, offline=True)
        _put(tmp_path, out, payloads[out])
    mona(tmp_path, "lock", offline=True)
    if difference == "unlocked":
        mona(tmp_path, "add", "url", sources["b"]["url"], "--out", "b", offline=True)
    else:
        _write_manifest(tmp_path, [("a", sources["a"])])
    for out in payloads:
        (tmp_path / out).unlink(missing_ok=True)
    before = _snapshot(tmp_path)
    assert not http_server.counts

    for selection, code in (((), 1), (("a", "b"), 2 if difference == "removed" else 1)):
        http_server.requests.clear()
        failed = mona(tmp_path, "restore", *selection, code=code)
        assert re.search(r"\bb\b", failed.stderr)
        assert not http_server.counts
        assert _snapshot(tmp_path) == before

    http_server.requests.clear()
    mona(tmp_path, "restore", "a")
    assert http_server.counts == {"/a": 1}
    assert not (tmp_path / "b").exists()
    restored = (tmp_path / "a").read_bytes()
    assert restored == payloads["a"]
    assert _lock(tmp_path)["files"]["a"] == _record(restored)
    assert _snapshot(tmp_path, *PROJECT_FILES) == {path: before[path] for path in PROJECT_FILES}


@pytest.mark.parametrize("algorithm", ["md5", "sha256"])
@pytest.mark.parametrize("selection", [(), ("a", "z")], ids=["full", "selective"])
@pytest.mark.parametrize("previous_lock", [True, False], ids=["existing-lock", "first-lock"])
def test_lock_checksum_mismatch_aborts_entire_update(
    tmp_path, mona, http_server, algorithm, selection, previous_lock,
):
    good_z, bad_z = b"declared z", b"unexpected z"
    expected = hashlib.new(algorithm, good_z, usedforsecurity=False).hexdigest()
    measured = hashlib.new(algorithm, bad_z, usedforsecurity=False).hexdigest()
    mona(tmp_path, "add", "url", http_server.base + "/a", "--out", "a", offline=True)
    mona(
        tmp_path, "add", "url", http_server.base + "/z", "--out", "z",
        "--checksum", f"{algorithm}:{expected}", offline=True,
    )
    _put(tmp_path, "a", b"original a")
    _put(tmp_path, "z", good_z)
    lock = tmp_path / "mona.lock"
    if previous_lock:
        mona(tmp_path, "lock", offline=True)
    original_lock = lock.read_bytes() if previous_lock else None
    _put(tmp_path, "a", b"different valid a")
    _put(tmp_path, "z", bad_z)
    before = _snapshot(tmp_path)

    failed = mona(tmp_path, "lock", *selection, code=1, offline=True)

    assert re.search(r"\bz\b", failed.stderr)
    assert all(value in failed.stderr.lower() for value in (algorithm, expected, measured))
    assert _snapshot(tmp_path) == before
    if previous_lock:
        assert lock.read_bytes() == original_lock
    else:
        assert not lock.exists()
    assert not http_server.counts


def test_full_rebuild_selective_update_and_pruning_are_deterministic(tmp_path, mona, http_server):
    first, second, full = (tmp_path / name for name in ("first", "second", "full"))
    payloads = {"a": b"local a", "b": b"direct URL b"}
    digest_b = _sha256(payloads["b"])
    source_a = {"kind": "local"}
    http_server.routes["/b"] = payloads["b"]
    source_b = _url(http_server.base + "/b", checksum="sha256:" + digest_b)
    uppercase_b = {"checksum": "sha256:" + digest_b.upper(), "url": source_b["url"], "kind": "url"}
    assert uppercase_b["checksum"] != source_b["checksum"]
    for root in (first, second, full):
        root.mkdir()
        for out, payload in payloads.items():
            _put(root, out, payload)
    _write_manifest(first, [("a", source_a), ("b", source_b)])
    _write_manifest(second, [("b", uppercase_b), ("a", source_a)], expanded=True)
    _write_manifest(full, [("a", source_a), ("b", dict(reversed(list(source_b.items()))))], expanded=True)
    with (full / "mona.toml").open("a", encoding="utf-8") as manifest:
        manifest.write("# Manifest comments do not change source identity.\n")

    mona(first, "lock", "a", offline=True, forbid_open=("b",))
    a_only = (first / "mona.lock").read_bytes()
    assert _lock(first)["files"] == {"a": _record(payloads["a"])}
    mona(first, "lock", "b", offline=True, forbid_open=("a",))
    mona(second, "lock", "b", offline=True, forbid_open=("a",))
    mona(second, "lock", "a", offline=True, forbid_open=("b",))
    mona(full, "lock", offline=True)

    first_bytes, second_bytes, full_bytes = ((root / "mona.lock").read_bytes() for root in (first, second, full))
    assert first_bytes == second_bytes == full_bytes
    lock = _lock(full)
    assert list(lock) == ["lock_version", "files"]
    assert list(lock["files"]) == ["a", "b"]
    assert lock == {
        "lock_version": SCHEMA_VERSION,
        "files": {"a": _record(payloads["a"]), "b": _record(payloads["b"])},
    }

    _write_manifest(first, [("a", source_a)])
    rebuild, selective, prune = (shutil.copytree(first, tmp_path / name) for name in ("rebuild", "selective", "prune"))
    b_before = {root: _snapshot(root, "b") for root in (rebuild, selective, prune)}

    mona(rebuild, "lock", offline=True, forbid_open=("b", "mona.lock"))
    assert (rebuild / "mona.lock").read_bytes() == a_only
    assert _snapshot(rebuild, "b") == b_before[rebuild]

    failed = mona(selective, "lock", "b", code=2, offline=True, forbid_open=("a", "b"))
    assert re.search(r"\bb\b", failed.stderr)
    assert (selective / "mona.lock").read_bytes() == first_bytes
    assert _snapshot(selective, "b") == b_before[selective]
    mona(selective, "lock", "a", offline=True, forbid_open=("b",))
    assert (selective / "mona.lock").read_bytes() == first_bytes
    assert _snapshot(selective, "b") == b_before[selective]

    (prune / "a").rename(prune / "a-aside")
    mona(prune, "lock", "--prune", offline=True, forbid_open=("a", "b", "a-aside"))
    assert (prune / "mona.lock").read_bytes() == a_only
    assert _snapshot(prune, "b") == b_before[prune]
    assert not http_server.counts


@pytest.mark.parametrize("published", [b"abc", b"xyz"], ids=["matching", "same-size-mismatch"])
def test_publish_locked_local_file_and_restore_from_outside_project(tmp_path, mona, http_server, published):
    author, reader, scratch = (tmp_path / name for name in ("author", "reader", "scratch"))
    for directory in (author, reader, scratch):
        directory.mkdir()
    path, data_url = "data/sample.txt", "/published.txt"
    url = http_server.base + data_url
    payload = b"abc"
    http_server.routes[data_url] = published
    _put(author, path, payload)
    mona(author, "add", "local", path, offline=True)
    mona(author, "lock", path, offline=True)
    original = _lock(author)["files"][path]
    assert original == _record(payload)
    before = _snapshot(author, "mona.lock", path)

    mona(author, "add", "--replace", "url", url, "--out", path, offline=True, forbid_open=(path,))
    assert _manifest(author) == {"version": SCHEMA_VERSION, "input": [{"out": path, "source": _url(url)}]}
    status = mona(author, "status", "--check", path, offline=True, forbid_open=(path,))
    assert _statuses(status) == [(path, "locked")]
    assert _snapshot(author, "mona.lock", path) == before

    assert not http_server.counts

    locked_author = _snapshot(author)
    for filename in PROJECT_FILES:
        shutil.copy2(author / filename, reader / filename)
    assert not (reader / path).exists()
    reader_before = _snapshot(reader, *PROJECT_FILES)
    matches = published == payload
    result = mona(scratch, "--project", str(reader), "restore", path, code=0 if matches else 1)
    assert http_server.requests == [("GET", data_url, {})]
    if matches:
        restored = (reader / path).read_bytes()
        assert restored == payload
        assert _record(restored) == original
    else:
        assert path in result.stderr
        assert original["sha256"] in result.stderr and _sha256(published) in result.stderr
        assert not (reader / path).exists()
        assert not list(reader.rglob(".mona-stage-*"))
    assert _snapshot(reader, *PROJECT_FILES) == reader_before
    assert _snapshot(author) == locked_author
    assert not list(scratch.iterdir())


@pytest.mark.parametrize("edited_file", PROJECT_FILES)
def test_lock_fetch_preserves_external_project_edit_during_transfer(tmp_path, mona, http_server, edited_file):
    route, out = "/sample", "sample"
    url = http_server.base + route
    mona(tmp_path, "add", "url", url, "--out", out, offline=True)
    _put(tmp_path, out, b"original bytes")
    mona(tmp_path, "lock", offline=True)
    (tmp_path / out).unlink()
    before = {path: (tmp_path / path).read_bytes() for path in PROJECT_FILES}
    edited = before[edited_file] + b"\n"

    def edit_then_respond():
        (tmp_path / edited_file).write_bytes(edited)
        return b"newly published bytes"

    http_server.routes[route] = edit_then_respond
    result = mona(tmp_path, "lock", "--fetch", "--jobs", "2", code=1)
    assert "project files changed during the command" in result.stderr
    assert http_server.counts == {route: 1}
    assert (tmp_path / out).read_bytes() == b"newly published bytes"
    assert not list(tmp_path.glob(".mona*"))
    assert {path: (tmp_path / path).read_bytes() for path in PROJECT_FILES} == {**before, edited_file: edited}


@pytest.mark.skipif(os.name == "nt", reason="creating symlinks on Windows may require elevated privileges")
@pytest.mark.parametrize("selective", [False, True], ids=["full", "selective"])
def test_lock_fetch_preserves_an_externally_edited_lock_symlink_target(tmp_path, mona, http_server, selective):
    route, out = "/sample", "sample"
    mona(tmp_path, "add", "url", http_server.base + route, "--out", out, offline=True)
    _put(tmp_path, out, b"original bytes")
    mona(tmp_path, "lock", offline=True)
    (tmp_path / out).unlink()
    lock = tmp_path / "mona.lock"
    target = tmp_path / "lock-target.json"
    lock.rename(target)
    lock.symlink_to(target.name)
    edited = b"\n" + target.read_bytes()

    def edit_then_respond():
        target.write_bytes(edited)
        return b"updated bytes"

    http_server.routes[route] = edit_then_respond
    options = {"forbid_open": (lock.name, target.name)} if not selective else {}
    args = [out] if selective else []
    result = mona(tmp_path, "lock", "--fetch", *args, code=1, **options)
    assert "project files changed during the command" in result.stderr
    assert http_server.counts == {route: 1}
    assert lock.readlink() == Path(target.name)
    assert target.read_bytes() == edited
    assert (tmp_path / out).read_bytes() == b"updated bytes"
    assert not list(tmp_path.glob(".mona*"))


def test_unknown_selection_precedes_opening_data_on_first_lock(tmp_path, mona):
    mona(tmp_path, "add", "local", "a", offline=True)
    _put(tmp_path, "a", b"valid a")
    _put(tmp_path, "unknown.txt", b"on disk but undeclared")
    before = _snapshot(tmp_path)

    failed = mona(tmp_path, "lock", "a", "unknown.txt", code=2, offline=True, forbid_open=("a", "unknown.txt"))

    assert "unknown.txt" in failed.stderr
    assert _snapshot(tmp_path) == before


def test_explicit_paths_are_validated_against_each_commands_input_set(tmp_path, mona, http_server):
    local = {"kind": "local"}
    mona(tmp_path, "add", "local", "a", "c", offline=True)
    _put(tmp_path, "a", b"declared and locked")
    _put(tmp_path, "c", b"lock only")
    _put(tmp_path, "disk-only.txt", b"neither declared nor locked")
    mona(tmp_path, "lock", offline=True)
    _write_manifest(tmp_path, [("a", local), ("b", _url(http_server.base + "/b"))])
    http_server.routes["/b"] = b"declared but unlocked"
    before = _snapshot(tmp_path)
    datasets = ("a", "b", "c", "disk-only.txt")

    for command, initial, outside_set in (
        ("fetch", "b", "c"), ("lock", "a", "c"), ("restore", "a", "c"),
        ("check", "a", "b"), ("status", "a", "./a"),
    ):
        for invalid in (outside_set, "disk-only.txt"):
            failed = mona(
                tmp_path, command, initial, invalid, code=2,
                offline=command not in ("fetch", "restore"), forbid_open=datasets,
            )
            assert re.search(rf"(?<![\w./]){re.escape(invalid)}(?![\w./])", failed.stderr)
            assert not http_server.counts
            assert _snapshot(tmp_path) == before

    status = mona(tmp_path, "status", "c", "b", "c", offline=True, forbid_open=datasets)
    assert _statuses(status) == [("b", "unlocked"), ("c", "removed")]
    checked = mona(tmp_path, "check", "c", "c", offline=True, forbid_open=("a", "b", "mona.toml"))
    assert _statuses(checked) == [("c", "ok")]
    assert _snapshot(tmp_path) == before
    assert not http_server.counts


def test_selective_lock_preserves_unselected_records_and_metadata_differences(tmp_path, mona):
    local = {"kind": "local"}
    mona(tmp_path, "add", "local", "a", "b", "c", offline=True)
    for out in ("a", "b", "c"):
        _put(tmp_path, out, out.encode())
    mona(tmp_path, "lock", offline=True)
    original = _lock(tmp_path)["files"]
    _write_manifest(tmp_path, [("d", local), ("b", _url("https://example.org/b")), ("a", local)])
    (tmp_path / "b").unlink()
    (tmp_path / "c").unlink()
    _put(tmp_path, "a", b"updated a")

    mona(tmp_path, "lock", "a", "a", offline=True, forbid_open=("b", "c", "d"))
    assert _lock(tmp_path)["files"] == {**original, "a": _record(b"updated a")}
    before = _snapshot(tmp_path)
    expected = [("a", "locked"), ("b", "locked"), ("c", "removed"), ("d", "unlocked")]
    assert _statuses(mona(tmp_path, "status", offline=True, forbid_open=("a",))) == expected
    assert _statuses(mona(tmp_path, "status", "--check", code=1, offline=True, forbid_open=("a",))) == expected
    assert _statuses(mona(tmp_path, "status", "--check", "a", "a", offline=True, forbid_open=("a",))) == [
        ("a", "locked"),
    ]
    assert _snapshot(tmp_path) == before


def test_failed_measurement_preserves_unselected_lock_only_record(tmp_path, mona):
    mona(tmp_path, "add", "local", "a", "b", "z", offline=True)
    for out in ("a", "b", "z"):
        _put(tmp_path, out, out.encode())
    mona(tmp_path, "lock", offline=True)
    _write_manifest(tmp_path, [(out, {"kind": "local"}) for out in ("a", "z")])
    _put(tmp_path, "a", b"valid new a")
    (tmp_path / "z").unlink()
    before = _snapshot(tmp_path)

    failed = mona(tmp_path, "lock", "a", "z", code=1, offline=True, forbid_open=("b",))

    assert re.search(r"\bz\b", failed.stderr)
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("previous_lock", [False, True], ids=["missing-lock", "no-removals"])
def test_prune_without_removed_records_leaves_project_untouched(tmp_path, mona, previous_lock):
    mona(tmp_path, "add", "local", "a", offline=True)
    _put(tmp_path, "a", b"a")
    if previous_lock:
        mona(tmp_path, "lock", offline=True)
        _put(tmp_path, "mona.lock", (json.dumps(_lock(tmp_path), indent=4) + "\n\n").encode())
        # A source change and an unlocked declaration are not removals.
        _write_manifest(tmp_path, [("a", _url("https://example.org/a")), ("b", {"kind": "local"})])
        _put(tmp_path, "b", b"b")
    before = _snapshot(tmp_path)

    mona(tmp_path, "lock", "--prune", "a", code=2, offline=True, forbid_open=("a", "b"))
    assert _snapshot(tmp_path) == before
    mona(tmp_path, "lock", "--prune", offline=True, forbid_open=("a", "b"))
    assert _snapshot(tmp_path) == before


def test_prune_removes_only_lock_only_records(tmp_path, mona):
    mona(tmp_path, "add", "local", "a", "b", "c", "e", offline=True)
    datasets = ("a", "b", "c", "d", "e")
    for out in datasets:
        _put(tmp_path, out, out.encode())
    mona(tmp_path, "lock", offline=True)
    original = _lock(tmp_path)["files"]
    local = {"kind": "local"}
    _write_manifest(tmp_path, [("a", local), ("b", _url("https://example.org/b")), ("d", local)])
    _put(tmp_path, "a", b"a was edited after locking")
    before = _snapshot(tmp_path, "mona.toml", *datasets)

    mona(tmp_path, "lock", "--prune", offline=True, forbid_open=datasets)

    assert _lock(tmp_path)["files"] == {out: original[out] for out in ("a", "b")}
    assert _statuses(mona(tmp_path, "status", offline=True, forbid_open=datasets)) == [
        ("a", "locked"), ("b", "locked"), ("d", "unlocked"),
    ]
    assert _snapshot(tmp_path, "mona.toml", *datasets) == before


def test_restore_verifies_and_resolves_exact_read_members(tmp_path, mona, http_server):
    author, reader = (tmp_path / name for name in ("author", "reader"))
    author.mkdir()
    reader.mkdir()
    run = "SRR1039508"
    members = [f"{run}_{mate}.fastq.gz" for mate in (1, 2)]
    outs = [f"fastq/{run}/{member}" for member in members]
    fastq = [f"@sample/{mate}\nACTG\n+\nIIII\n".encode() for mate in (1, 2)]
    original = [gzip.compress(payload, mtime=0) for payload in fastq]
    sources = [
        {"kind": "reads", "archive": "ena", "run": run, "distribution": "ena_fastq", "member": member}
        for member in members
    ]
    report = "/ena-report"
    ena_url = http_server.base + report
    route = ["/published/" + member for member in members]
    http_server.routes.update(zip(route, original))

    def publish_report(*paths):
        payloads = [http_server.routes[path] for path in paths]
        http_server.routes[report] = json.dumps([{
            "run_accession": run,
            "fastq_ftp": ";".join(http_server.base + path for path in paths),
            "fastq_md5": ";".join(hashlib.md5(payload, usedforsecurity=False).hexdigest() for payload in payloads),
            "fastq_bytes": ";".join(str(len(payload)) for payload in payloads),
        }]).encode()

    def assert_exact_transfers(*paths):
        actual = http_server.counts
        assert actual.pop(report, 0) > 0
        assert actual == Counter(paths)
        queries = [query for _, path, query in http_server.requests if path == report]
        assert all(query.get("accession") == [run] for query in queries)
        http_server.requests.clear()

    mona(author, "add", "local", *outs, offline=True)
    for out, payload in zip(outs, original):
        _put(author, out, payload)
    mona(author, "lock", offline=True)
    lock_before = _snapshot(author, "mona.lock")

    publish_report(*route)
    mona(author, "add", "--replace", "reads", run, "--out-dir", "fastq", ena_url=ena_url)
    assert_exact_transfers()
    assert _manifest(author) == {
        "version": SCHEMA_VERSION,
        "input": [{"out": out, "source": source} for out, source in zip(outs, sources)],
    }
    assert _statuses(mona(author, "status", "--check", offline=True, forbid_open=outs)) == [
        (out, "locked") for out in outs
    ]
    assert _snapshot(author, "mona.lock") == lock_before
    assert _lock(author) == {
        "lock_version": SCHEMA_VERSION,
        "files": {out: _record(payload) for out, payload in zip(outs, original)},
    }
    assert not http_server.counts

    author_before = _snapshot(author)
    mona(author, "restore", *outs, offline=True)
    assert not http_server.counts
    assert _snapshot(author) == author_before

    for filename in PROJECT_FILES:
        shutil.copy2(author / filename, reader / filename)
    reader_before = _snapshot(reader)

    # Equivalent decompressed content cannot stand in for the locked gzip bytes.
    recompressed = gzip.compress(fastq[1], compresslevel=0, mtime=1)
    assert gzip.decompress(recompressed) == gzip.decompress(original[1])
    assert recompressed != original[1]
    http_server.routes[route[1]] = recompressed
    publish_report(*route)
    assert outs[1] in mona(reader, "restore", outs[1], code=1, ena_url=ena_url).stderr
    assert {p.name for p in reader.rglob("*") if p.is_file()} == set(PROJECT_FILES)
    assert _snapshot(reader, *PROJECT_FILES) == reader_before
    assert_exact_transfers(route[1])

    # An extra member never substitutes for a missing exact member.
    extra = f"/published/{run}_unpaired.fastq.gz"
    http_server.routes[extra] = gzip.compress(b"@extra\nA\n+\nI\n", mtime=0)
    publish_report(route[0], extra)
    unavailable = mona(reader, "restore", outs[1], code=1, ena_url=ena_url)
    assert outs[1] in unavailable.stderr
    assert_exact_transfers()
    assert {p.name for p in reader.rglob("*") if p.is_file()} == set(PROJECT_FILES)
    assert _snapshot(reader, *PROJECT_FILES) == reader_before

    # The same literal members may move and change order in the catalog.
    moved = ["/mirror/" + member for member in members]
    http_server.routes.update(zip(moved, original))
    publish_report(extra, *reversed(moved))
    mona(reader, "restore", ena_url=ena_url)
    assert_exact_transfers(*moved)
    assert _snapshot(reader, *PROJECT_FILES) == reader_before
    assert _snapshot(author) == author_before
    assert {p.relative_to(reader).as_posix() for p in reader.rglob("*") if p.is_file()} == {
        *PROJECT_FILES, *outs,
    }
    for out, original_bytes in zip(outs, original):
        restored = (reader / out).read_bytes()
        assert restored == original_bytes
        assert _lock(reader)["files"][out] == _record(restored)

    # Read only the lock and local files during the offline check.
    (reader / "mona.toml").unlink()
    offline_before = _snapshot(reader)
    assert _statuses(mona(reader, "check", offline=True)) == [(out, "ok") for out in outs]
    assert _snapshot(reader) == offline_before
    assert not http_server.counts


def test_fetch_validates_new_url_bytes_and_ignores_the_lock(tmp_path, mona, http_server):
    out, route = "raw/file.dat", "/file"
    payload = b"expected bytes"
    checksum = "md5:" + hashlib.md5(payload, usedforsecurity=False).hexdigest()
    url = http_server.base + route
    mona(tmp_path, "add", "url", url, "--out", out, "--checksum", checksum, offline=True)
    declaration = _snapshot(tmp_path, "mona.toml")
    assert not (tmp_path / "mona.lock").exists()

    http_server.routes[route] = b"unexpected bytes"
    failed = mona(tmp_path, "fetch", code=1)
    assert out in failed.stderr and checksum.split(":")[1] in failed.stderr
    assert http_server.counts == {route: 1}
    assert {p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file()} == {"mona.toml"}
    assert _snapshot(tmp_path, "mona.toml") == declaration

    http_server.requests.clear()
    http_server.routes[route] = payload
    _put(tmp_path, "mona.lock", b"irrelevant malformed lock")
    project_before = _snapshot(tmp_path, *PROJECT_FILES)
    mona(tmp_path, "fetch", out, out, forbid_open=("mona.lock",))
    assert http_server.counts == {route: 1}
    assert (tmp_path / out).read_bytes() == payload
    assert _snapshot(tmp_path, *PROJECT_FILES) == project_before

    before = _snapshot(tmp_path)
    http_server.requests.clear()
    mona(tmp_path, "fetch", out, offline=True, forbid_open=("mona.lock", out))
    assert not http_server.counts
    assert _snapshot(tmp_path) == before

    (tmp_path / "mona.lock").unlink()
    mona(tmp_path, "lock", offline=True)
    assert _lock(tmp_path) == {
        "lock_version": SCHEMA_VERSION,
        "files": {out: _record(payload)},
    }

    # Restore verifies the lock even if the manifest's acquisition checksum differs.
    _write_manifest(tmp_path, [(out, _url(url, checksum="md5:" + "0" * 32))])
    (tmp_path / out).unlink()
    http_server.requests.clear()
    before = _snapshot(tmp_path, *PROJECT_FILES)
    assert _statuses(mona(tmp_path, "restore")) == [(out, "restored")]
    assert http_server.counts == {route: 1}
    assert (tmp_path / out).read_bytes() == payload
    assert _snapshot(tmp_path, *PROJECT_FILES) == before


def test_restore_reuses_matching_data_preserves_conflicts_and_rejects_unknown_paths(tmp_path, mona, http_server):
    out, route = "a.txt", "/a"
    original = b"abc"
    http_server.routes[route] = original
    mona(tmp_path, "add", "url", http_server.base + route, "--out", out, offline=True)
    _put(tmp_path, out, original)
    mona(tmp_path, "lock", offline=True)
    before = _snapshot(tmp_path)
    mona(tmp_path, "restore", out, offline=True)
    assert _snapshot(tmp_path) == before

    _put(tmp_path, out, b"xyz")
    conflict = _snapshot(tmp_path)
    assert out in mona(tmp_path, "restore", out, code=1, offline=True).stderr
    assert _snapshot(tmp_path) == conflict

    (tmp_path / out).unlink()
    missing = _snapshot(tmp_path)
    assert "unknown.txt" in mona(tmp_path, "restore", out, "unknown.txt", code=2).stderr
    assert _snapshot(tmp_path) == missing
    assert not http_server.counts

    mona(tmp_path, "restore", out, out)
    assert http_server.requests == [("GET", route, {})]
    assert (tmp_path / out).read_bytes() == original


def test_local_check_and_failed_full_lock_are_offline(tmp_path, mona):
    paths = {R1: b"left", R2: b"right"}
    for out, payload in paths.items():
        _put(tmp_path, out, payload)
    mona(tmp_path, "add", "local", R2, R1, offline=True)
    mona(tmp_path, "lock", offline=True)
    locked = _snapshot(tmp_path, "mona.lock")

    # A missing file prevents a partial lock update for the other.
    _put(tmp_path, R1, b"LEFT")
    (tmp_path / R2).unlink()
    checked = mona(tmp_path, "check", code=1, offline=True)
    rows = list(csv.DictReader(checked.stdout.splitlines(), delimiter="\t"))
    assert [(row["out"], row["status"]) for row in rows] == [(R1, "mismatch"), (R2, "missing")]
    assert [row["sha256"] for row in rows] == [_sha256(paths[R1]), _sha256(paths[R2])]
    assert R2 in mona(tmp_path, "lock", code=1, offline=True).stderr
    assert _snapshot(tmp_path, "mona.lock") == locked

    _put(tmp_path, R1, paths[R1])
    (tmp_path / R2).mkdir()
    checked = mona(tmp_path, "check", code=1, offline=True)
    assert _statuses(checked) == [(R1, "ok"), (R2, "unreadable")]
    assert _statuses(mona(tmp_path, "check", R1, offline=True, forbid_open=(R2,))) == [(R1, "ok")]


def test_add_local_conflict_does_not_write_any_of_the_batch(tmp_path, mona):
    for out in (R1, R2):
        _put(tmp_path, out, b"local bytes")
    mona(tmp_path, "add", "url", "http://127.0.0.1/occupied", "--out", R2, offline=True)
    before = _snapshot(tmp_path)
    assert R2 in mona(tmp_path, "add", "local", R1, R2, code=2, offline=True).stderr
    assert _snapshot(tmp_path) == before
