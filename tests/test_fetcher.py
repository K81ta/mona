import ctypes
import gzip
import hashlib
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from mona import fetcher
from mona.models import DataError


def sha256(payload):
    return hashlib.sha256(payload).hexdigest()


def record(source, payload):
    return {"source": source, "size_bytes": len(payload), "sha256": sha256(payload)}


def write(project, out, payload):
    path = project / out
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


def files(project):
    return sorted(path.relative_to(project).as_posix() for path in project.rglob("*"))


def unexpected(*args, **kwargs):
    pytest.fail(f"Unexpected call: {args!r} {kwargs!r}")


@pytest.fixture
def server():
    routes = {}
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((self.path, self.headers.get("Accept-Encoding")))
            status, body, extra = routes.get(self.path, (404, b"Unavailable", {}))
            self.send_response(status)
            for key, value in {"Content-Length": str(len(body)), **extra}.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as http:
        worker = threading.Thread(target=http.serve_forever)
        worker.start()
        try:
            yield f"http://127.0.0.1:{http.server_port}", routes, requests
        finally:
            http.shutdown()
            worker.join()


def test_measure_and_check_without_writes_or_network(tmp_path, monkeypatch):
    src = {"kind": "local"}
    wire = gzip.compress(b"sequence", mtime=0)
    write(tmp_path, "valid.gz", wire)
    write(tmp_path, "wrong.txt", b"wrong")
    write(tmp_path, "wrong-size.gz", wire)
    write(tmp_path, "empty", b"")
    (tmp_path / "directory").mkdir()
    if hasattr(os, "mkfifo"):
        os.mkfifo(tmp_path / "fifo")
    expected = {
        "valid.gz": (record(src, wire), "ok"),
        "empty": (record(src, b""), "ok"),
        "absent": (record(src, b""), "missing"),
        "directory": (record(src, b""), "unreadable"),
        "wrong.txt": (record(src, b"right"), "mismatch"),
        "wrong-size.gz": ({**record(src, wire), "size_bytes": len(wire) + 1}, "mismatch"),
    }
    if hasattr(os, "mkfifo"):
        expected["fifo"] = (record(src, b""), "unreadable")
    before = files(tmp_path)
    monkeypatch.setattr(fetcher, "_retrieve", unexpected)
    assert fetcher.measure(tmp_path, "valid.gz") == (len(wire), sha256(wire))
    assert fetcher.measure(tmp_path, "empty") == (0, sha256(b""))
    with fetcher.project_lock(tmp_path, write=False):
        assert fetcher.check(tmp_path, {out: item for out, (item, _) in expected.items()}) == [
            {"out": out, "status": status, "sha256": item["sha256"]}
            for out, (item, status) in sorted(expected.items())
        ]
    assert files(tmp_path) == before


@pytest.mark.parametrize("alias", ["alias", "alias/child"])
def test_check_detects_collisions_only_between_selected_paths(tmp_path, alias):
    src = {"kind": "local"}
    wire = b"data"
    write(tmp_path, "original", wire)
    try:
        (tmp_path / "alias").symlink_to("original")
    except OSError:
        pytest.skip("creating a symbolic link requires platform permission")
    locked = {out: record(src, wire) for out in ("original", alias)}
    assert fetcher.check(tmp_path, locked) == [
        {"out": out, "status": "unreadable", "sha256": sha256(wire)} for out in sorted(locked)
    ]
    assert fetcher.check(tmp_path, {"original": locked["original"]}) == [
        {"out": "original", "status": "ok", "sha256": sha256(wire)}
    ]


def test_check_reports_unusable_symlink_destinations_as_unreadable(tmp_path):
    src = {"kind": "local"}
    try:
        (tmp_path / "escape").symlink_to(tmp_path.parent, target_is_directory=True)
        (tmp_path / "root").symlink_to(tmp_path, target_is_directory=True)
    except OSError:
        pytest.skip("creating a symbolic link requires platform permission")
    locked = {out: record(src, b"") for out in ("escape", "root")}
    assert fetcher.check(tmp_path, locked) == [
        {"out": out, "status": "unreadable", "sha256": sha256(b"")} for out in sorted(locked)
    ]


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory flock")
def test_project_lock_blocks_an_independent_writer_without_creating_a_guard(tmp_path):
    import fcntl

    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with fetcher.project_lock(tmp_path, write=False):
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
        with fetcher.project_lock(tmp_path), pytest.raises(BlockingIOError):
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(fd)
    assert files(tmp_path) == []


def test_windows_mutex_uses_a_named_handle_and_releases_it_on_error(tmp_path, monkeypatch):
    handle = 87
    kernel = SimpleNamespace(
        CreateMutexW=Mock(return_value=handle),
        WaitForSingleObject=Mock(side_effect=[0x102, 0x80]),
        ReleaseMutex=Mock(return_value=True),
        CloseHandle=Mock(return_value=True),
    )
    load = Mock(return_value=kernel)
    monkeypatch.setattr(ctypes, "WinDLL", load, raising=False)
    with pytest.raises(RuntimeError, match="during project operation"), fetcher._windows_lock(tmp_path):
        raise RuntimeError("during project operation")
    load.assert_called_once_with("kernel32", use_last_error=True)
    identity = sha256(os.fsencode(os.path.normcase(tmp_path.resolve())))
    kernel.CreateMutexW.assert_called_once_with(None, False, f"Global\\mona-project-{identity}")
    assert kernel.WaitForSingleObject.call_args_list == [call(handle, 100)] * 2
    kernel.ReleaseMutex.assert_called_once_with(handle)
    kernel.CloseHandle.assert_called_once_with(handle)
    assert files(tmp_path) == []


def test_install_restores_locked_and_new_files_and_never_retrieves_matches(tmp_path, server):
    root, routes, requests = server
    wire = gzip.compress(b"first", mtime=0) + gzip.compress(b"second", mtime=0)
    routes["/archive"] = (302, b"", {"Location": "/bytes"})
    routes["/bytes"] = (200, wire, {"Content-Encoding": "gzip"})
    routes["/empty"] = (200, b"", {})
    locked_out = "inputs/reads/data.gz"
    entries = {
        locked_out: {"kind": "url", "url": root + "/archive"},
        "inputs/empty": {"kind": "url", "url": root + "/empty"},
        "inputs/local": {"kind": "local"},
        "already-present": {"kind": "url", "url": root + "/unavailable"},
    }
    locked = {locked_out: record(entries[locked_out], wire)}
    write(tmp_path, "inputs/local", b"supplied")
    write(tmp_path, "already-present", b"present")
    manifest = write(tmp_path, "mona.toml", b"manifest")
    lock = write(tmp_path, "mona.lock", b"snapshot")
    with fetcher.project_lock(tmp_path):
        fetcher.install(tmp_path, entries, locked, locate=unexpected)
        fetcher.install(tmp_path, entries, locked, locate=unexpected)
    assert sorted(requests) == [("/archive", "identity"), ("/bytes", "identity"), ("/empty", "identity")]
    assert (tmp_path / locked_out).read_bytes() == wire
    assert (tmp_path / "inputs/empty").read_bytes() == b""
    assert lock.read_bytes() == b"snapshot" and manifest.read_bytes() == b"manifest"
    assert files(tmp_path) == ["already-present", "inputs", "inputs/empty", "inputs/local",
                               "inputs/reads", locked_out, "mona.lock", "mona.toml"]


@pytest.mark.parametrize("kind", ["local", "url"])
def test_existing_mismatch_and_missing_local_never_trigger_transfer(tmp_path, monkeypatch, kind):
    uri = {"url": "https://example.org/item"} if kind == "url" else {}
    src = {"kind": kind, **uri}
    missing = "nested/local"
    original = write(tmp_path, "different", b"bad")
    lock = record(src, b"good")
    monkeypatch.setattr(fetcher, "_retrieve", unexpected)
    with pytest.raises(DataError) as error:
        fetcher.install(tmp_path, {"different": src, missing: {"kind": "local"}}, {"different": lock},
                        locate=unexpected)
    message = str(error.value)
    assert "different: Existing destination conflicts" in message and "expected size 4" in message
    assert "measured size 3" in message and sha256(b"good") in message and sha256(b"bad") in message
    assert f"{missing}: Missing local input" in message
    assert original.read_bytes() == b"bad"
    assert files(tmp_path) == ["different"]


@pytest.mark.parametrize("algorithm", ["md5", "sha256"])
def test_recipe_checksum_applies_to_remote_and_existing_bytes(tmp_path, server, algorithm):
    root, routes, requests = server
    wire = b"the distribution"
    routes["/file"] = (200, wire, {})
    checksum = hashlib.new(algorithm, wire, usedforsecurity=False).hexdigest().upper()
    src = {"kind": "url", "url": root + "/file", "checksum": f"{algorithm}:{checksum}"}
    entries = {"nested/file": src}
    fetcher.install(tmp_path, entries, {}, locate=unexpected)
    fetcher.install(tmp_path, entries, {}, locate=unexpected)
    final = tmp_path / "nested/file"
    assert final.read_bytes() == wire and len(requests) == 1

    final.write_bytes(b"manually supplied wrong data")
    with pytest.raises(DataError, match=r"nested/file: Existing destination checksum mismatch"):
        fetcher.install(tmp_path, entries, {}, locate=unexpected)
    assert final.read_bytes() == b"manually supplied wrong data" and len(requests) == 1

    final.unlink()
    routes["/file"] = (200, b"different source bytes", {})
    with pytest.raises(DataError, match=r"nested/file: Transfer checksum mismatch"):
        fetcher.install(tmp_path, entries, {}, locate=unexpected)
    assert files(tmp_path) == ["nested"] and len(requests) == 2


def test_matching_lock_supplies_integrity_expectations_for_every_locked_operation(tmp_path, server):
    root, routes, requests = server
    wire = b"locked input"
    routes["/file"] = (200, wire, {})
    out = "file"
    src = {"kind": "url", "url": root + "/file", "checksum": "sha256:" + sha256(b"recipe-only expectation")}
    entries = {out: src}
    locked = {out: record(src, wire)}
    fetcher.install(tmp_path, entries, locked, locate=unexpected)
    fetcher.install(tmp_path, entries, locked, locate=unexpected)
    fetcher.install(tmp_path, entries, locked, locate=unexpected, verify_source=True)
    assert (tmp_path / out).read_bytes() == wire and len(requests) == 2


def test_verify_source_retrieves_even_for_existing_file_without_writing(tmp_path, server, monkeypatch):
    root, routes, requests = server
    out = "reads/R1.fq.gz"
    src = {"kind": "reads", "archive": "ena", "run": "SRR1039508", "format": "ena_fastq", "member": "R1.fq.gz"}
    wire = gzip.compress(b"same sequence", mtime=0)
    url = "/file?token=private"
    routes[url] = (200, wire, {"Content-Encoding": "gzip"})
    calls = []

    def locate(source):
        assert source == src
        calls.append(source)
        return root + url

    entries = {out: src}
    locked = {out: record(src, wire)}
    fetcher.install(tmp_path, entries, locked, locate=locate)
    assert (tmp_path / out).read_bytes() == wire
    write(tmp_path, "mona.toml", b"manifest")
    write(tmp_path, "mona.lock", b"snapshot")
    before = files(tmp_path)
    monkeypatch.setattr(fetcher, "_stage", unexpected)
    monkeypatch.setattr(fetcher, "_directory", unexpected)
    fetcher.install(tmp_path, entries, locked, locate=locate, verify_source=True)

    recompressed = gzip.compress(b"same sequence", mtime=1)
    assert len(wire) == len(recompressed)
    routes[url] = (200, recompressed, {"Content-Encoding": "gzip"})
    with pytest.raises(DataError) as error:
        fetcher.install(tmp_path, entries, locked, locate=locate, verify_source=True)
    message = str(error.value)
    assert f"{out}: Source mismatch" in message
    assert f"expected size {len(wire)} bytes and SHA-256 {sha256(wire)}" in message
    assert f"measured size {len(wire)} bytes and SHA-256 {sha256(recompressed)}" in message

    del routes[url]
    with pytest.raises(DataError, match=r"reads/R1.fq.gz: Retrieval failed: HTTP status 404") as error:
        fetcher.install(tmp_path, entries, locked, locate=locate, verify_source=True)
    assert "private" not in str(error.value)
    assert requests == [(url, "identity")] * 4 and len(calls) == 4
    assert files(tmp_path) == before
    assert (tmp_path / out).read_bytes() == wire
    assert (tmp_path / "mona.toml").read_bytes() == b"manifest"
    assert (tmp_path / "mona.lock").read_bytes() == b"snapshot"


def test_verify_source_has_no_destination_create_and_requires_matching_remote_lock(tmp_path, server):
    root, routes, requests = server
    routes["/file"] = (200, b"direct", {})
    src = {"kind": "url", "url": root + "/file"}
    local = {"kind": "local"}
    out = "missing/parents/data"
    entries = {out: src}
    locked = {out: record(src, b"direct")}
    fetcher.install(tmp_path, entries, locked, locate=unexpected, verify_source=True)
    assert files(tmp_path) == []
    selection = {
        **entries,
        "local": local,
        "new": src,
        "stale": {**src, "url": root + "/changed"},
    }
    with pytest.raises(DataError) as error:
        fetcher.install(tmp_path, selection, {**locked, "local": record(local, b""), "stale": record(src, b"")},
                        locate=unexpected, verify_source=True)
    assert "local: local input has no remote source" in str(error.value)
    assert "new: source verification requires a matching lock record" in str(error.value)
    assert "stale: source verification requires a matching lock record" in str(error.value)
    assert requests == [("/file", "identity")] and files(tmp_path) == []


@pytest.mark.parametrize("failure", ["digest", "size", "truncated", "partial", "unavailable"])
def test_failed_transfer_leaves_neither_stage_nor_destination(tmp_path, server, failure):
    root, routes, requests = server
    out = "deeply/nested/missing"
    src = {"kind": "url", "url": root + "/file"}
    wire = b"wire"
    locked = {}
    if failure == "truncated":
        routes["/file"] = (200, wire, {"Content-Length": "5"})
    elif failure == "partial":
        routes["/file"] = (206, wire, {"Content-Range": "bytes 0-3/5"})
    elif failure in {"digest", "size"}:
        routes["/file"] = (200, wire, {})
        expected = record(src, b"diff" if failure == "digest" else wire)
        locked[out] = {**expected, "size_bytes": len(wire) + int(failure == "size")}
    with pytest.raises(DataError) as error:
        fetcher.install(tmp_path, {out: src}, locked, locate=unexpected)
    if failure in {"digest", "size"}:
        assert "Source mismatch" in str(error.value)
    else:
        assert "Retrieval failed" in str(error.value)
    assert len(requests) == 1 and files(tmp_path) == []


def test_ftp_uses_the_same_consumers_for_install_and_source_verification(tmp_path, monkeypatch):
    wire = b"one" + b"two"
    calls = []

    class FTP:
        def __init__(self, *, timeout):
            assert timeout > 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def connect(self, hostname, port):
            calls.append((hostname, port))

        def login(self):
            calls.append("anonymous")

        def retrbinary(self, command, receive, *, blocksize):
            calls.append(command)
            assert blocksize > 0
            receive(b"one")
            receive(b"two")

    monkeypatch.setattr(fetcher.ftplib, "FTP", FTP)
    src = {"kind": "url", "url": "ftp://example.org:2121/path/encoded%20filename"}
    entries = {"file": src}
    locked = {"file": record(src, wire)}
    fetcher.install(tmp_path, entries, locked, locate=unexpected)
    fetcher.install(tmp_path, entries, locked, locate=unexpected, verify_source=True)
    assert (tmp_path / "file").read_bytes() == wire
    assert calls == [("example.org", 2121), "anonymous", "RETR /path/encoded filename"] * 2

    src = {"kind": "url", "url": "ftp://example.org/data%0D%0AQUIT"}
    with pytest.raises(DataError, match="Retrieval failed: invalid FTP file path"):
        fetcher.install(tmp_path, {"invalid": src}, {}, locate=unexpected)
    assert len(calls) == 6 and files(tmp_path) == ["file"]


@pytest.mark.parametrize("matches", [True, False])
def test_publication_does_not_replace_a_file_created_during_transfer(tmp_path, server, monkeypatch, matches):
    root, routes, requests = server
    wire = b"source bytes"
    routes["/file"] = (200, wire, {})
    src = {"kind": "url", "url": root + "/file"}
    out = "nested/file"
    compete = wire if matches else b"user bytes"
    link = fetcher._link

    def concurrent_write(*args):
        (tmp_path / out).write_bytes(compete)
        return link(*args)

    monkeypatch.setattr(fetcher, "_link", concurrent_write)
    if matches:
        fetcher.install(tmp_path, {out: src}, {}, locate=unexpected)
    else:
        with pytest.raises(DataError, match=r"nested/file: Existing destination conflicts"):
            fetcher.install(tmp_path, {out: src}, {}, locate=unexpected)
    assert (tmp_path / out).read_bytes() == compete
    assert len(requests) == 1 and files(tmp_path) == ["nested", "nested/file"]


def test_keyboard_interrupt_removes_partial_stage(tmp_path, monkeypatch):
    def stop(url, receive):
        receive(b"unfinished")
        raise KeyboardInterrupt

    monkeypatch.setattr(fetcher, "_http", stop)
    src = {"kind": "url", "url": "https://example.org/file"}
    with pytest.raises(KeyboardInterrupt):
        fetcher.install(tmp_path, {"not/created": src}, {}, locate=unexpected)
    assert files(tmp_path) == []
