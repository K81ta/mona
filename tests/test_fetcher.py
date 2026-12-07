import ctypes
import gzip
import hashlib
import os
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from mona import cli, fetcher, models, operations, providers
from mona.models import DataError, SpecError
from mona.providers import LocatedSource


def sha256(payload):
    return hashlib.sha256(payload).hexdigest()


def fingerprint(payload):
    return {"size_bytes": len(payload), "sha256": sha256(payload)}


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
def opened_files(monkeypatch):
    opened = []
    original = fetcher._open_regular

    @contextmanager
    def record_open(directory, name):
        with original(directory, name) as handle:
            opened.append(name)
            yield handle

    monkeypatch.setattr(fetcher, "_open_regular", record_open)
    return opened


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
    wire = gzip.compress(b"sequence", mtime=0)
    write(tmp_path, "valid.gz", wire)
    write(tmp_path, "wrong.txt", b"wrong")
    write(tmp_path, "wrong-size.gz", wire)
    write(tmp_path, "empty", b"")
    (tmp_path / "directory").mkdir()
    if hasattr(os, "mkfifo"):
        os.mkfifo(tmp_path / "fifo")
    expected = {
        "valid.gz": (fingerprint(wire), "ok"),
        "empty": (fingerprint(b""), "ok"),
        "absent": (fingerprint(b""), "missing"),
        "directory": (fingerprint(b""), "unreadable"),
        "wrong.txt": (fingerprint(b"right"), "mismatch"),
        "wrong-size.gz": ({**fingerprint(wire), "size_bytes": len(wire) + 1}, "mismatch"),
    }
    if hasattr(os, "mkfifo"):
        expected["fifo"] = (fingerprint(b""), "unreadable")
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


@pytest.mark.parametrize("algorithm", ["md5", "sha256"])
def test_measure_checks_declared_checksum_in_the_same_read(tmp_path, monkeypatch, algorithm):
    wire = gzip.compress(b"actual bytes", mtime=0)
    write(tmp_path, "input.gz", wire)
    original = fetcher._open_regular
    open_file = Mock(wraps=original)
    monkeypatch.setattr(fetcher, "_open_regular", open_file)
    monkeypatch.setattr(fetcher, "_retrieve", unexpected)

    def digest(payload):
        return hashlib.new(algorithm, payload, usedforsecurity=False).hexdigest()

    assert fetcher.measure(tmp_path, "input.gz", checksum=f"{algorithm}:{digest(wire)}") == (
        len(wire), sha256(wire),
    )
    assert open_file.call_count == 1
    expected = digest(b"different bytes")
    with pytest.raises(DataError, match=f"Checksum mismatch: expected {algorithm}:{expected}, "
                                       f"measured {algorithm}:{digest(wire)}"):
        fetcher.measure(tmp_path, "input.gz", checksum=f"{algorithm}:{expected}")
    assert open_file.call_count == 2


@pytest.mark.parametrize("alias", ["alias", "alias/child"])
def test_check_detects_collisions_only_between_selected_paths(tmp_path, alias):
    wire = b"data"
    write(tmp_path, "original", wire)
    try:
        (tmp_path / "alias").symlink_to("original")
    except OSError:
        pytest.skip("creating a symbolic link requires platform permission")
    locked = {out: fingerprint(wire) for out in ("original", alias)}
    assert fetcher.check(tmp_path, locked) == [
        {"out": out, "status": "unreadable", "sha256": sha256(wire)} for out in sorted(locked)
    ]
    assert fetcher.check(tmp_path, {"original": locked["original"]}) == [
        {"out": "original", "status": "ok", "sha256": sha256(wire)}
    ]


def test_check_reports_unusable_symlink_destinations_as_unreadable(tmp_path):
    try:
        (tmp_path / "escape").symlink_to(tmp_path.parent, target_is_directory=True)
        (tmp_path / "root").symlink_to(tmp_path, target_is_directory=True)
    except OSError:
        pytest.skip("creating a symbolic link requires platform permission")
    locked = {out: fingerprint(b"") for out in ("escape", "root")}
    assert fetcher.check(tmp_path, locked) == [
        {"out": out, "status": "unreadable", "sha256": sha256(b"")} for out in sorted(locked)
    ]


def test_check_and_sync_do_not_read_existing_files_with_the_wrong_size(tmp_path, monkeypatch):
    write(tmp_path, "input", b"too short")
    wire = b"the expected input bytes"
    locked = {"input": fingerprint(wire)}
    original = fetcher._open_regular

    @contextmanager
    def prohibit_reading(directory, name):
        with original(directory, name) as (_, size):
            yield SimpleNamespace(read=unexpected), size

    monkeypatch.setattr(fetcher, "_open_regular", prohibit_reading)
    assert fetcher.check(tmp_path, locked) == [{"out": "input", "status": "mismatch", "sha256": sha256(wire)}]
    with pytest.raises(DataError, match=r"input: Existing destination conflicts.*measured size 9 bytes"):
        fetcher.sync(tmp_path, {"input": {"kind": "local"}}, expected=locked, locate=unexpected)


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


def test_sync_measures_existing_and_acquires_missing_files(tmp_path, server, opened_files):
    root, routes, requests = server
    wire = gzip.compress(b"first", mtime=0) + gzip.compress(b"second", mtime=0)
    routes["/archive"] = (302, b"", {"Location": "/bytes"})
    routes["/bytes"] = (200, wire, {"Content-Encoding": "gzip"})
    routes["/empty"] = (200, b"", {})
    compressed_out = "inputs/reads/data.gz"
    entries = {
        compressed_out: {"kind": "url", "url": root + "/archive"},
        "inputs/empty": {"kind": "url", "url": root + "/empty"},
        "inputs/local": {"kind": "local"},
        "already-present": {"kind": "url", "url": root + "/unavailable"},
    }
    write(tmp_path, "inputs/local", b"supplied")
    write(tmp_path, "already-present", b"present")
    manifest = write(tmp_path, "mona.toml", b"manifest")
    lock = write(tmp_path, "mona.lock", b"snapshot")
    contents = {"already-present": b"present", "inputs/empty": b"", "inputs/local": b"supplied", compressed_out: wire}
    locked = {out: fingerprint(payload) for out, payload in contents.items()}
    with fetcher.project_lock(tmp_path):
        measured, rows = fetcher.sync(tmp_path, entries, locate=unexpected)
        assert measured == locked
        assert rows == [
            {"out": "already-present", "status": "present"},
            {"out": "inputs/empty", "status": "fetched"},
            {"out": "inputs/local", "status": "present"},
            {"out": compressed_out, "status": "fetched"},
        ]
        assert sorted(opened_files) == ["already-present", "local"]
        verified, rows = fetcher.sync(tmp_path, entries, expected=locked, locate=unexpected)
        assert verified == locked
        assert rows == [
            {"out": out, "status": "present"} for out in sorted(entries)
        ]
    assert sorted(requests) == [("/archive", "identity"), ("/bytes", "identity"), ("/empty", "identity")]
    assert (tmp_path / compressed_out).read_bytes() == wire
    assert (tmp_path / "inputs/empty").read_bytes() == b""
    assert lock.read_bytes() == b"snapshot" and manifest.read_bytes() == b"manifest"
    assert files(tmp_path) == ["already-present", "inputs", "inputs/empty", "inputs/local",
                               "inputs/reads", compressed_out, "mona.lock", "mona.toml"]


@pytest.mark.parametrize("kind", ["local", "url"])
def test_existing_mismatch_never_triggers_transfer(tmp_path, monkeypatch, kind):
    uri = {"url": "https://example.org/item"} if kind == "url" else {}
    src = {"kind": kind, **uri}
    original = write(tmp_path, "different", b"bad")
    pending = {"kind": "url", "url": "https://example.org/pending"}
    monkeypatch.setattr(fetcher, "_retrieve", unexpected)
    with pytest.raises(DataError) as error:
        fetcher.sync(
            tmp_path, {"different": src, "pending": pending},
            expected={"different": fingerprint(b"good"), "pending": fingerprint(b"unrequested")},
            locate=unexpected,
        )
    message = str(error.value)
    assert "different: Existing destination conflicts" in message and "expected size 4" in message
    assert "measured size 3" in message and sha256(b"good") in message
    assert sha256(b"bad") not in message
    assert original.read_bytes() == b"bad"
    assert files(tmp_path) == ["different"]


@pytest.mark.parametrize("verify", [False, True])
@pytest.mark.parametrize("conflict", ["directory", "file-parent", "missing-local", "alias", "escape"])
def test_transfer_preflights_every_selected_destination(tmp_path, monkeypatch, verify, conflict):
    source = {"kind": "url", "url": "https://example.org/file"}
    entries = {"a-request": source, "z-conflict": source}
    path = tmp_path / "z-conflict"
    if conflict == "directory":
        path.mkdir()
    elif conflict == "file-parent":
        path.write_bytes(b"user data")
        entries["z-conflict/file"] = entries.pop("z-conflict")
    elif conflict == "missing-local":
        entries["z-conflict"] = {"kind": "local"}
    else:
        try:
            path.symlink_to("a-request" if conflict == "alias" else "../outside-project")
        except OSError:
            pytest.skip("creating a symbolic link requires platform permission")
    monkeypatch.setattr(fetcher, "_retrieve", unexpected)
    expected_error = SpecError if conflict in {"alias", "escape"} else DataError
    before = files(tmp_path)
    locked = {out: fingerprint(b"unused") for out in entries} if verify else None
    with pytest.raises(expected_error, match="z-conflict"):
        fetcher.sync(tmp_path, entries, expected=locked, locate=unexpected)
    assert files(tmp_path) == before


@pytest.mark.parametrize("algorithm", ["md5", "sha256"])
def test_sync_checks_declared_checksum_when_measuring_downloads_and_existing_data(tmp_path, server, algorithm):
    root, routes, requests = server
    wire = b"the distribution"
    routes["/file"] = (200, wire, {})
    checksum = hashlib.new(algorithm, wire, usedforsecurity=False).hexdigest().upper()
    src = {"kind": "url", "url": root + "/file", "checksum": f"{algorithm}:{checksum}"}
    entries = {"nested/file": src}
    fetcher.sync(tmp_path, entries, locate=unexpected)
    final = tmp_path / "nested/file"
    assert final.read_bytes() == wire and len(requests) == 1

    final.write_bytes(b"manually supplied wrong data")
    with pytest.raises(DataError, match=r"nested/file: Checksum mismatch"):
        fetcher.sync(tmp_path, entries, locate=unexpected)
    assert final.read_bytes() == b"manually supplied wrong data" and len(requests) == 1

    final.unlink()
    routes["/file"] = (200, b"different source bytes", {})
    with pytest.raises(DataError, match=r"nested/file: Transfer checksum mismatch"):
        fetcher.sync(tmp_path, entries, locate=unexpected)
    assert files(tmp_path) == ["nested"] and len(requests) == 2


def test_sync_verification_uses_locked_bytes_as_its_integrity_expectations(tmp_path, server):
    root, routes, requests = server
    wire = b"locked input"
    routes["/file"] = (200, wire, {})
    out = "file"
    src = {"kind": "url", "url": root + "/file", "checksum": "sha256:" + sha256(b"recipe-only expectation")}
    entries, locked = {out: src}, {out: fingerprint(wire)}
    assert fetcher.sync(tmp_path, entries, expected=locked, locate=unexpected) == (
        locked, [{"out": out, "status": "restored"}],
    )
    assert fetcher.sync(tmp_path, entries, expected=locked, locate=unexpected) == (
        locked, [{"out": out, "status": "present"}],
    )
    assert (tmp_path / out).read_bytes() == wire and len(requests) == 1


def test_sync_resolves_declared_archive_member_and_checks_compressed_bytes(tmp_path, server):
    root, routes, requests = server
    out = "reads/R1.fq.gz"
    src = {"kind": "reads", "archive": "ena", "run": "SRR1039508", "distribution": "ena_fastq", "member": "R1.fq.gz"}
    wire = gzip.compress(b"same sequence", mtime=0)
    url = "/file?token=private"
    routes[url] = (200, wire, {"Content-Encoding": "gzip"})
    calls = []

    def locate(source):
        assert source == src
        calls.append(source)
        return LocatedSource(root + url, 0, "md5:" + "0" * 32)

    entries, locked = {out: src}, {out: fingerprint(wire)}
    fetcher.sync(tmp_path, entries, expected=locked, locate=locate)
    final = tmp_path / out
    assert final.read_bytes() == wire
    write(tmp_path, "mona.toml", b"manifest")
    write(tmp_path, "mona.lock", b"snapshot")
    fetcher.sync(tmp_path, entries, expected=locked, locate=unexpected)
    final.unlink()
    before = files(tmp_path)

    recompressed = gzip.compress(b"same sequence", mtime=1)
    assert len(wire) == len(recompressed)
    routes[url] = (200, recompressed, {"Content-Encoding": "gzip"})
    with pytest.raises(DataError) as error:
        fetcher.sync(tmp_path, entries, expected=locked, locate=locate)
    message = str(error.value)
    assert f"{out}: Source mismatch" in message
    assert f"expected size {len(wire)} bytes and SHA-256 {sha256(wire)}" in message
    assert f"measured size {len(wire)} bytes and SHA-256 {sha256(recompressed)}" in message

    del routes[url]
    with pytest.raises(DataError, match=r"reads/R1.fq.gz: Retrieval failed: HTTP status 404") as error:
        fetcher.sync(tmp_path, entries, expected=locked, locate=locate)
    assert "private" not in str(error.value)
    assert requests == [(url, "identity")] * 3 and len(calls) == 3
    assert files(tmp_path) == before
    assert (tmp_path / "mona.toml").read_bytes() == b"manifest"
    assert (tmp_path / "mona.lock").read_bytes() == b"snapshot"


@pytest.mark.parametrize("failure", ["digest", "size", "truncated", "partial", "unavailable"])
def test_failed_transfer_leaves_neither_stage_nor_destination(tmp_path, server, failure):
    root, routes, requests = server
    out = "deeply/nested/missing"
    src = {"kind": "url", "url": root + "/file"}
    wire = b"wire"
    expected = fingerprint(wire)
    if failure == "truncated":
        routes["/file"] = (200, wire, {"Content-Length": "5"})
    elif failure == "partial":
        routes["/file"] = (206, wire, {"Content-Range": "bytes 0-3/5"})
    elif failure in {"digest", "size"}:
        routes["/file"] = (200, wire, {})
        expected = fingerprint(b"diff" if failure == "digest" else wire)
        expected["size_bytes"] = len(wire) + int(failure == "size")
    with pytest.raises(DataError) as error:
        fetcher.sync(tmp_path, {out: src}, expected={out: expected}, locate=unexpected)
    if failure in {"digest", "size"}:
        assert "Source mismatch" in str(error.value)
    else:
        assert "Retrieval failed" in str(error.value)
    assert len(requests) == (4 if failure == "truncated" else 1)
    assert files(tmp_path) == []


def test_sync_streams_ftp_bytes_into_the_destination(tmp_path, monkeypatch):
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
    fetcher.sync(tmp_path, {"fetched": src}, locate=unexpected)
    fetcher.sync(tmp_path, {"restored": src}, expected={"restored": fingerprint(wire)}, locate=unexpected)
    assert (tmp_path / "fetched").read_bytes() == (tmp_path / "restored").read_bytes() == wire
    assert calls == [("example.org", 2121), "anonymous", "RETR /path/encoded filename"] * 2

    src = {"kind": "url", "url": "ftp://example.org/data%0D%0AQUIT"}
    with pytest.raises(DataError, match="Retrieval failed: invalid FTP file path"):
        fetcher.sync(tmp_path, {"invalid": src}, locate=unexpected)
    assert len(calls) == 6 and files(tmp_path) == ["fetched", "restored"]


@pytest.mark.parametrize("matches", [True, False])
@pytest.mark.parametrize("verify", [False, True])
def test_publication_does_not_replace_a_file_created_during_transfer(tmp_path, server, monkeypatch, matches, verify):
    root, routes, requests = server
    wire = b"source bytes"
    routes["/file"] = (200, wire, {})
    src = {"kind": "url", "url": root + "/file"}
    out = "nested/file"
    compete = wire if matches else b"other bytes!"
    link = fetcher._link

    def concurrent_write(*args):
        (tmp_path / out).write_bytes(compete)
        return link(*args)

    monkeypatch.setattr(fetcher, "_link", concurrent_write)
    selected = {out: src}
    locked = {out: fingerprint(wire)}
    expected = locked if verify else None
    if matches:
        assert fetcher.sync(tmp_path, selected, expected=expected, locate=unexpected) == (
            locked, [{"out": out, "status": "present"}],
        )
    else:
        with pytest.raises(DataError, match=r"nested/file: Existing destination conflicts"):
            fetcher.sync(tmp_path, selected, expected=expected, locate=unexpected)
    assert (tmp_path / out).read_bytes() == compete
    assert len(requests) == 1 and files(tmp_path) == ["nested", "nested/file"]


def test_publication_rejects_parent_redirected_during_transfer(tmp_path, monkeypatch):
    project = tmp_path / "project"
    outside = tmp_path / "outside"
    project.mkdir()
    outside.mkdir()
    parent = project / "nested"
    try:
        parent.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("creating a symbolic link requires platform permission")
    parent.unlink()

    def redirect(url, receive, reset, *, stop, retry):
        receive(b"downloaded")
        parent.symlink_to(outside, target_is_directory=True)

    monkeypatch.setattr(fetcher, "_http", redirect)
    src = {"kind": "url", "url": "https://example.org/file"}
    with pytest.raises(DataError, match=r"nested/file: .*escapes the project"):
        fetcher.sync(project, {"nested/file": src}, locate=unexpected)
    assert files(outside) == [] and files(project) == ["nested"]


def test_keyboard_interrupt_removes_partial_stage(tmp_path, monkeypatch):
    def interrupt(url, receive, reset, *, stop, retry):
        receive(b"unfinished")
        raise KeyboardInterrupt

    monkeypatch.setattr(fetcher, "_http", interrupt)
    src = {"kind": "url", "url": "https://example.org/file"}
    with pytest.raises(KeyboardInterrupt):
        fetcher.sync(tmp_path, {"not/created": src}, locate=unexpected)
    assert files(tmp_path) == []


def test_sync_reads_once_and_commits_once_only_when_needed(tmp_path, server, opened_files, capsys, monkeypatch):
    root, routes, requests = server
    disk, wire = b"locally present", b"downloaded bytes"
    disk_checksum = hashlib.md5(disk, usedforsecurity=False).hexdigest()
    routes["/remote"] = (200, wire, {})
    write(tmp_path, "z-existing", disk)
    existing = ["add", root + "/unused", "--out", "z-existing", "--checksum", f"md5:{disk_checksum}"]
    remote = ["add", root + "/remote", "--out", "a-download"]
    for args in (existing, remote):
        assert cli.main(["--project", str(tmp_path), *args]) == 0
    capsys.readouterr()
    commit = Mock(wraps=operations.commit)
    monkeypatch.setattr(operations, "commit", commit)

    assert cli.main(["--project", str(tmp_path), "sync", "--jobs", "2"]) == 0
    assert opened_files == ["z-existing"]
    assert (tmp_path / "a-download").read_bytes() == wire
    lock_path = tmp_path / "mona.lock"
    locked = {"a-download": fingerprint(wire), "z-existing": fingerprint(disk)}
    assert lock_path.read_bytes() == models.serialize_lock(locked).encode()
    assert commit.call_count == 1 and commit.call_args.args[0] == lock_path
    assert capsys.readouterr().out.splitlines() == [
        "out\tsize_bytes\tsha256",
        f"a-download\t{len(wire)}\t{sha256(wire)}",
        f"z-existing\t{len(disk)}\t{sha256(disk)}",
    ]
    assert requests == [("/remote", "identity")]

    for mode in ([], ["--locked"], ["--update"]):
        opened_files.clear()
        assert cli.main(["--project", str(tmp_path), "sync", *mode]) == 0
        assert sorted(opened_files) == ["a-download", "z-existing"]
        assert commit.call_count == 1
        assert requests == [("/remote", "identity")]

    opened_files.clear()
    write(tmp_path, "z-existing", b"wrong local bytes")
    assert cli.main(["--project", str(tmp_path), "sync", "--update", "z-existing"]) == 1
    assert "z-existing: Checksum mismatch" in capsys.readouterr().err
    assert opened_files == ["z-existing"]
    assert lock_path.read_bytes() == models.serialize_lock(locked).encode()
    assert commit.call_count == 1
    assert requests == [("/remote", "identity")]


@pytest.mark.parametrize("with_checksum", [False, True])
def test_sync_requires_update_to_accept_changed_upstream_bytes(tmp_path, server, capsys, with_checksum):
    root, routes, requests = server
    original = b"the old content"
    changed = b"the new content"
    assert len(original) == len(changed)
    project = ["--project", str(tmp_path)]
    flags = ["--checksum", f"sha256:{sha256(original)}"] if with_checksum else []
    final = write(tmp_path, "output", original)
    assert cli.main([*project, "add", root + "/payload", "--out", "output", *flags]) == 0
    assert cli.main([*project, "sync"]) == 0
    lock_path = tmp_path / "mona.lock"
    baseline = lock_path.read_bytes()
    routes["/payload"] = (200, changed, {})

    assert cli.main([*project, "sync", "--update"]) == 0
    assert not requests
    assert final.read_bytes() == original
    assert lock_path.read_bytes() == baseline
    final.unlink()
    capsys.readouterr()

    for mode in ([], ["--locked"]):
        assert cli.main([*project, "sync", *mode]) == 1
        assert "Source mismatch" in capsys.readouterr().err
        assert not final.exists()
        assert lock_path.read_bytes() == baseline
    assert cli.main([*project, "sync", "--update"]) == int(with_checksum)
    if with_checksum:
        assert "Transfer checksum mismatch" in capsys.readouterr().err
        assert not final.exists()
        assert lock_path.read_bytes() == baseline
    else:
        assert final.read_bytes() == changed
        assert lock_path.read_text() == models.serialize_lock({"output": fingerprint(changed)})
    assert not list(tmp_path.rglob(".mona-stage-*"))
    assert requests == [("/payload", "identity")] * 3


def test_cli_sync_missing_local_aborts_before_staging_or_network(tmp_path, monkeypatch, capsys):
    project = ["--project", str(tmp_path)]
    assert cli.main([*project, "add", "https://example.org/file", "--out", "a-remote"]) == 0
    assert cli.main([*project, "add", "b-present", "z-local"]) == 0
    capsys.readouterr()
    existing = write(tmp_path, "b-present", b"existing local")
    before = models.serialize_lock({"prior": fingerprint(b"prior bytes")}).encode()
    lock_path = write(tmp_path, "mona.lock", before)
    manifest = (tmp_path / "mona.toml").read_bytes()
    monkeypatch.setattr(fetcher, "_stage", unexpected)
    monkeypatch.setattr(fetcher, "_http", unexpected)
    monkeypatch.setattr(fetcher, "_open_regular", unexpected)
    monkeypatch.setattr(operations, "MetadataClient", unexpected)

    assert cli.main([*project, "sync", "--jobs", "2"]) == 1
    output = capsys.readouterr()
    assert output.out == "" and "z-local: Missing local input" in output.err
    assert files(tmp_path) == ["b-present", "mona.lock", "mona.toml"]
    assert existing.read_bytes() == b"existing local"
    assert lock_path.read_bytes() == before
    assert (tmp_path / "mona.toml").read_bytes() == manifest


@pytest.mark.parametrize("matches", [True, False])
def test_sync_measures_the_winner_of_a_publish_race(tmp_path, server, monkeypatch, opened_files, capsys, matches):
    root, routes, requests = server
    wire, different = b"archive", b"outside"
    routes["/remote"] = (200, wire, {})
    assert cli.main(["--project", str(tmp_path), "add", root + "/remote", "--out", "output"]) == 0
    capsys.readouterr()
    before = models.serialize_lock({"prior": fingerprint(b"prior bytes")}).encode()
    lock_path = write(tmp_path, "mona.lock", before)
    link = fetcher._link
    candidate = wire if matches else different

    def race(*args):
        (tmp_path / "output").write_bytes(candidate)
        return link(*args)

    monkeypatch.setattr(fetcher, "_link", race)
    assert cli.main(["--project", str(tmp_path), "sync"]) == (0 if matches else 1)
    assert (tmp_path / "output").read_bytes() == candidate
    assert opened_files == ["output"]
    after = models.serialize_lock({"output": fingerprint(candidate)}).encode() if matches else before
    assert lock_path.read_bytes() == after
    assert requests == [("/remote", "identity")]
    assert files(tmp_path) == ["mona.lock", "mona.toml", "output"]
    if not matches:
        assert "output: Existing destination conflicts" in capsys.readouterr().err


@pytest.mark.parametrize("prior_lock", [False, True])
@pytest.mark.parametrize("failure", ["checksum", "unavailable"])
def test_parallel_sync_failure_keeps_the_lock_and_cleans_staging(
        tmp_path, server, monkeypatch, capsys, prior_lock, failure):
    root, routes, requests = server
    wire = b"expected"
    routes["/good?token=private-good"] = (200, wire, {})
    if failure == "checksum":
        routes["/bad?token=private-bad"] = (200, b"mismatch", {})
    entries = {"good": "SRR1", "bad": "SRR2"}
    manifest = "version = 6\n" + "".join(
        f'\n[[input]]\nout = "{out}"\n'
        f'source = {{ kind = "reads", archive = "ena", run = "{run}", distribution = "ena_fastq", member = "{out}" }}\n'
        for out, run in entries.items()
    )
    manifest_path = write(tmp_path, "mona.toml", manifest.encode())
    lock_path = tmp_path / "mona.lock"
    before = models.serialize_lock({"prior": fingerprint(b"prior bytes")}).encode()
    if prior_lock:
        lock_path.write_bytes(before)

    both_started = threading.Barrier(2, timeout=10)
    good_published = threading.Event()
    link = fetcher._link

    def locate(self, source):
        both_started.wait()
        member = source["member"]
        if member == "bad":
            assert good_published.wait(10)
        checksum = hashlib.md5(wire, usedforsecurity=False).hexdigest()
        return LocatedSource(f"{root}/{member}?token=private-{member}", len(wire), f"md5:{checksum}")

    def track_publish(*args):
        link(*args)
        good_published.set()

    monkeypatch.setattr(providers.ProviderClient, "locate_source", locate)
    monkeypatch.setattr(fetcher, "_link", track_publish)

    assert cli.main(["--project", str(tmp_path), "sync", "--jobs", "2"]) == 1
    assert (tmp_path / "good").read_bytes() == wire and not (tmp_path / "bad").exists()
    assert not any(tmp_path.rglob(".mona-stage-*"))
    if prior_lock:
        assert lock_path.read_bytes() == before
    else:
        assert not lock_path.exists()
    logs = capsys.readouterr()
    assert logs.out == ""
    error = "Transfer checksum mismatch" if failure == "checksum" else "HTTP status 404"
    assert error in logs.err and "private-" not in logs.err
    assert manifest_path.read_bytes() == manifest.encode()
    assert requests == [("/good?token=private-good", "identity"), ("/bad?token=private-bad", "identity")]


@pytest.mark.parametrize(("size", "checksum", "error", "requests_expected"), [
    (10, None, "Transfer size mismatch", 1),
    ("secret", None, "invalid transfer size", 0),
    (None, "sha256:secret", "invalid transfer checksum", 0),
])
def test_sync_rejects_bad_transfer_metadata(tmp_path, server, size, checksum, error, requests_expected):
    root, routes, requests = server
    routes["/file?token=secret"] = (200, b"remote bytes", {})
    entries = {"file": {"kind": "zenodo", "record": "123", "member": "file"}}

    def locate(_):
        return LocatedSource(root + "/file?token=secret", size, checksum)

    with pytest.raises(DataError, match=error) as failure:
        fetcher.sync(tmp_path, entries, locate=locate)
    assert "secret" not in str(failure.value)
    assert len(requests) == requests_expected
    assert files(tmp_path) == []


def test_sync_redacts_credentials_in_rejected_transfer_url(tmp_path):
    entries = {"file": {"kind": "zenodo", "record": "123", "member": "file"}}

    def locate(_):
        return LocatedSource("https://user:secret@example.org/file?token=private")

    with pytest.raises(DataError, match="invalid transfer URL") as failure:
        fetcher.sync(tmp_path, entries, locate=locate)
    assert all(value not in str(failure.value) for value in ("secret", "private", "example.org"))
    assert files(tmp_path) == []
