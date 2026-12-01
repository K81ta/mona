import errno
import gzip
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from mona import fetcher
from mona.models import DataError, SpecError


def checksum(blob, algorithm="sha256"):
    return f"{algorithm}:{hashlib.new(algorithm, blob).hexdigest()}"


def distribution(member, blob, *, path=None, pinned=True):
    file = {
        "member": member,
        "path": path or f"data/genome/{member}",
        "url": f"https://archive.example/{member}",
        "size_bytes": len(blob),
    }
    if pinned:
        file["checksum"] = checksum(blob, "md5")
    return file


def archive_set(*files):
    return {
        "category": "reference",
        "spec": {"provider": "ensembl", "species": "human", "release": 113},
        "resolved": {"provider": "ensembl", "species": "human", "release": 113},
        "files": list(files),
    }


def locked(*files, **datasets):
    if files:
        datasets["genome"] = archive_set(*files)
    return {"lock_version": 3, "directory": "data", "datasets": datasets}


def install(lock, project, **options):
    with fetcher.project_lock(project):
        return fetcher.install(lock, project, **options)


@pytest.fixture
def downloader(monkeypatch):
    dispatch, requests = {}, []

    def download(url, archive, file, stop):
        requests.append((url, archive))
        response = dispatch[url]
        if callable(response):
            response(archive, file, stop)
        else:
            archive.write_bytes(response)
            fetcher._control(archive).unlink(missing_ok=True)

    monkeypatch.setattr(fetcher, "_download", download)
    return dispatch, requests


def test_check_status_and_preflight_never_access_unselected_payloads(tmp_path, downloader, monkeypatch):
    ok = distribution("ok", b"match")
    mismatch = distribution("mismatch", b"match")
    unreadable = distribution("unreadable", b"match")
    missing = distribution("missing", b"match", pinned=False)
    unpinned = distribution("unpinned", b"match", pinned=False)
    other = distribution("excluded", b"other", path="data/other/excluded", pinned=False)
    lock = locked(ok, mismatch, unreadable, missing, unpinned, other=archive_set(other))
    (tmp_path / ok["path"]).parent.mkdir(parents=True)
    (tmp_path / ok["path"]).write_bytes(b"match")
    (tmp_path / mismatch["path"]).write_bytes(b"wrong")
    (tmp_path / unpinned["path"]).write_bytes(b"match")
    (tmp_path / unreadable["path"]).mkdir()
    paths_before = sorted(tmp_path.rglob("*"))
    measure = fetcher._measure
    inspected = []

    def watched(path, *args, **kwargs):
        inspected.append(path)
        return measure(path, *args, **kwargs)

    monkeypatch.setattr(fetcher, "_measure", watched)
    with pytest.raises(SpecError, match=r"(?s)install --pin.*genome: data/genome/missing.*genome: data/genome/unpinned"):
        install(lock, tmp_path, only=["genome"])
    assert inspected == [] and downloader[1] == []
    with fetcher.project_lock(tmp_path, write=False):
        rows = fetcher.check(lock, tmp_path, only=["genome"])
    assert rows == [
        {"name": "genome", "path": file["path"], "status": status, "checksum": file.get("checksum", "")}
        for file, status in [(mismatch, "mismatch"), (missing, "missing"), (ok, "ok"),
                             (unpinned, "unpinned"), (unreadable, "unreadable")]
    ]
    assert [p.name for p in inspected] == ["mismatch", "missing", "ok", "unpinned", "unreadable"]
    assert downloader[1] == [] and sorted(tmp_path.rglob("*")) == paths_before
    with pytest.raises(SpecError, match="unknown dataset"):
        fetcher.check(lock, tmp_path, only=["unknown"])


def test_pin_check_bsd_then_commit_before_reporting_conflict(tmp_path, downloader):
    wire = bytes(range(256)) * 4 + b"x"
    file = distribution("genome.fa", wire, pinned=False)
    file.pop("size_bytes")
    file["bsd_sum"] = [1144, 2]  # Unix sum -r, independent of Mona.
    old = b"preexisting bytes"
    final = tmp_path / file["path"]
    final.parent.mkdir(parents=True)
    final.write_bytes(old)
    dispatch, requests = downloader
    dispatch[file["url"]] = wire
    unselected = distribution("excluded", b"not requested", path="data/other/excluded", pinned=False)
    lock = locked(file, other=archive_set(unselected))
    saves = []

    def commit(updated):
        assert final.read_bytes() == old
        assert "checksum" not in file
        saved = updated["datasets"]["genome"]["files"][0]
        assert saved == {**file, "checksum": checksum(wire), "checksum_source": "first-acquisition"}
        saves.append(updated)

    with pytest.raises(DataError, match=f"expected {checksum(wire)}, actual {checksum(old)}"):
        install(lock, tmp_path, only=["genome"], pin=True, commit=commit)
    assert len(saves) == 1 and file["checksum"] == checksum(wire)
    assert file["checksum_source"] == "first-acquisition"
    assert final.read_bytes() == old
    assert len(requests) == 1 and requests[0][1].read_bytes() == wire
    final.unlink()
    install(saves[0], tmp_path, only=["genome"])
    assert final.read_bytes() == wire
    assert len(requests) == 1 and not requests[0][1].exists()


@pytest.mark.parametrize("failure", ["size", "BSD sum", "incomplete", "commit failure"])
def test_unverified_or_unsaved_first_use_stays_unpublished(tmp_path, downloader, failure):
    wire = b"source"
    file = distribution("source", wire, pinned=False)
    lock = locked(file)
    dispatch, requests = downloader
    dispatch[file["url"]] = wire
    commits = []

    def commit(updated):
        commits.append(updated)
        if failure == "commit failure":
            raise OSError(failure)

    if failure == "size":
        file["size_bytes"] += 1
    if failure == "BSD sum":
        file["bsd_sum"] = [0, 1]
    if failure == "incomplete":
        def incomplete(archive, *_):
            archive.write_bytes(wire)
            fetcher._control(archive).write_bytes(b"unfinished")
        dispatch[file["url"]] = incomplete
    with pytest.raises(DataError, match=failure.capitalize() if failure == "size" or failure == "incomplete" else failure):
        install(lock, tmp_path, pin=True, commit=commit)
    assert len(requests) == 1
    assert len(commits) == int(failure == "commit failure")
    assert "checksum" not in file and not (tmp_path / file["path"]).exists()


def test_parallel_partial_success_retains_only_verified_pins(tmp_path, downloader):
    good = distribution("a", b"a", pinned=False)
    absent = distribution("b", b"b", pinned=False)
    incomplete = distribution("c", b"c", pinned=False)
    lock = locked(good, absent, incomplete)
    dispatch, requests = downloader
    ready = threading.Barrier(3)

    def success(archive, *_):
        ready.wait(timeout=5)
        archive.write_bytes(b"a")

    def http_error(archive, file, stop):
        ready.wait(timeout=5)
        raise fetcher._TransportError(3, file["path"])

    def early_eof(archive, file, stop):
        ready.wait(timeout=5)
        archive.write_bytes(b"")
        fetcher._control(archive).write_bytes(b"checkpoint")
        raise fetcher._TransportError(1, file["path"])

    dispatch.update({good["url"]: success, absent["url"]: http_error, incomplete["url"]: early_eof})
    saves = []
    with pytest.raises(DataError, match=r"(?s)data/genome/b.*data/genome/c"):
        install(lock, tmp_path, pin=True, jobs=3, commit=saves.append)
    assert good["checksum"] == checksum(b"a") and len(saves) == 1
    assert (tmp_path / good["path"]).read_bytes() == b"a"
    assert "checksum" not in absent and "checksum" not in incomplete
    assert not (tmp_path / absent["path"]).exists() and not (tmp_path / incomplete["path"]).exists()

    def retry_from_start(archive, *_):
        assert not archive.exists() and not fetcher._control(archive).exists()
        archive.write_bytes(b"c")

    dispatch.update({absent["url"]: b"b", incomplete["url"]: retry_from_start})
    install(lock, tmp_path, pin=True, commit=saves.append)
    assert sorted(url for url, _ in requests[3:]) == [absent["url"], incomplete["url"]]
    assert good["checksum"] == saves[1]["datasets"]["genome"]["files"][0]["checksum"]
    assert len(saves) == 2
    assert all((tmp_path / f["path"]).read_bytes() == f["member"].encode() for f in (good, absent, incomplete))


@pytest.mark.parametrize("has_stable_url", [False, True])
def test_only_failed_locked_member_renews_without_changing_lock(tmp_path, downloader, has_stable_url):
    good = distribution("a", b"a")
    moved = distribution("b", b"b")
    lock = locked(good, moved)
    stale = moved["url"] if has_stable_url else "https://archive.example/b?signature=temporary-old"
    fresh = "https://archive.example/b?signature=temporary-new"
    if not has_stable_url:
        moved.pop("url")
    dispatch, requests = downloader

    def inaccessible(archive, file, stop):
        raise fetcher._TransportError(3, file["path"])

    dispatch.update({good["url"]: b"a", stale: inaccessible, fresh: b"b"})
    locations = []

    def locate(resolved, spec, file):
        assert resolved is lock["datasets"]["genome"]["resolved"]
        assert spec is lock["datasets"]["genome"]["spec"]
        assert file is moved
        locations.append(file["member"])
        return stale if not has_stable_url and len(locations) == 1 else fresh

    before = repr(lock)
    install(lock, tmp_path, locate=locate)
    assert sorted(url for url, _ in requests) == sorted([good["url"], stale, fresh])
    assert locations == ["b"] * (1 if has_stable_url else 2)
    assert repr(lock) == before
    install(lock, tmp_path, locate=locate)
    assert len(requests) == 3


def test_direct_url_uses_spec_and_has_no_fallback(tmp_path, downloader):
    direct = {"path": "result.bin", "checksum": checksum(b"direct")}
    url = "https://example.org/direct"
    lock = locked(target={"category": "url", "spec": {"url": url}, "files": [direct]})
    dispatch, requests = downloader

    def inaccessible(archive, file, stop):
        raise fetcher._TransportError(3, file["path"])

    dispatch[url] = inaccessible
    with pytest.raises(DataError, match="aria2c status 3"):
        install(lock, tmp_path, locate=lambda *_: pytest.fail("direct URL was renewed"))
    assert len(requests) == 1 and requests[0][0] == url


def test_mismatch_and_identified_local_io_skip_renewal(tmp_path, downloader):
    mismatch = distribution("mismatch", b"a")
    unable = distribution("unable", b"b")
    filesystem = distribution("disk-full", b"c", pinned=False)
    dispatch, requests = downloader
    dispatch[mismatch["url"]] = b"wrong bytes"

    def blocked_read(archive, file, stop):
        archive.mkdir()

    def disk_full(archive, file, stop):
        raise fetcher._TransportError(9, file["path"])

    dispatch[unable["url"]] = blocked_read
    dispatch[filesystem["url"]] = disk_full
    lock = locked(mismatch, unable, filesystem)
    with pytest.raises(DataError) as error:
        install(lock, tmp_path, pin=True, commit=lambda _: pytest.fail("wrote lock"),
                locate=lambda *_: pytest.fail("renewed after a content or local I/O failure"))
    assert f"expected {checksum(b'a', 'md5')}, actual {checksum(b'wrong bytes', 'md5')}" in str(error.value)
    assert "Not a regular staging file" in str(error.value) and "Local aria2c failure" in str(error.value)
    stages = dict(requests)
    assert not stages[mismatch["url"]].exists()
    assert "checksum" not in filesystem
    dispatch.update({mismatch["url"]: b"a", unable["url"]: b"b", filesystem["url"]: b"c"})
    stages[unable["url"]].rmdir()
    install(lock, tmp_path, pin=True, commit=lambda _: None)
    assert (tmp_path / mismatch["path"]).read_bytes() == b"a"


@pytest.mark.parametrize("matches", [False, True])
def test_atomic_non_overwrite_for_file_appearing_at_publication(tmp_path, downloader, monkeypatch, matches):
    file = distribution("item", b"archive")
    wire = b"archive" if matches else b"newly created"
    dispatch, requests = downloader
    dispatch[file["url"]] = b"archive"
    final = tmp_path / file["path"]
    link = os.link

    def compete(source, target, **kwargs):
        final.write_bytes(wire)
        return link(source, target, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "link", compete)
        if matches:
            install(locked(file), tmp_path)
        else:
            with pytest.raises(DataError, match=f"expected {file['checksum']}, actual {checksum(wire, 'md5')}"):
                install(locked(file), tmp_path)
    assert final.read_bytes() == wire
    if not matches:
        final.unlink()
        install(locked(file), tmp_path)
        assert final.read_bytes() == b"archive"
    assert len(requests) == 1


def test_cross_filesystem_conflict_retains_committed_pin_and_verified_source(tmp_path, downloader, monkeypatch):
    original = b"existing user data"
    payload = b"distribution bytes"
    file = distribution("item", payload, pinned=False)
    lock = locked(file)
    dispatch, requests = downloader
    dispatch[file["url"]] = payload
    final = tmp_path / file["path"]
    link = fetcher._link
    local_attempts = []

    def separate_mount(source, target, parent, *, source_parent=None):
        if str(source).endswith(".download"):
            raise OSError(errno.EXDEV, "Cross-device link")
        temporary = final.parent / os.path.basename(source)
        assert temporary.read_bytes() == payload
        if os.name != "nt":
            assert temporary.stat().st_mode & 0o077 == 0
        if not local_attempts:
            final.write_bytes(original)
        local_attempts.append(temporary)
        return link(source, target, parent, source_parent=source_parent)

    monkeypatch.setattr(fetcher, "_link", separate_mount)
    commits = []
    with pytest.raises(DataError, match=f"expected {checksum(payload)}, actual {checksum(original)}"):
        install(lock, tmp_path, pin=True, commit=commits.append)
    assert len(commits) == 1 and file["checksum"] == checksum(payload)
    assert final.read_bytes() == original
    archive = requests[0][1]
    assert archive.read_bytes() == payload
    assert not local_attempts[0].exists()

    final.unlink()
    install(lock, tmp_path)
    assert final.read_bytes() == payload and len(requests) == 1
    assert not archive.exists() and all(not stage.exists() for stage in local_attempts)


def test_cross_filesystem_copy_is_verified_before_publication(tmp_path, downloader, monkeypatch):
    payload = b"source bytes"
    corrupted = b"not source bytes"
    file = distribution("item", payload)
    dispatch, requests = downloader
    dispatch[file["url"]] = payload
    final = tmp_path / file["path"]
    link = fetcher._link

    def separate_mount(source, target, parent, *, source_parent=None):
        if str(source).endswith(".download"):
            raise OSError(errno.EXDEV, "Cross-device link")
        return link(source, target, parent, source_parent=source_parent)

    monkeypatch.setattr(fetcher, "_link", separate_mount)
    with monkeypatch.context() as patch:
        patch.setattr(fetcher.shutil, "copyfileobj", lambda source, target, size: target.write(corrupted))
        with pytest.raises(DataError, match=f"expected {file['checksum']}, actual {checksum(corrupted, 'md5')}"):
            install(locked(file), tmp_path)
    assert requests[0][1].read_bytes() == payload
    assert not final.exists() and list(final.parent.iterdir()) == []
    install(locked(file), tmp_path)
    assert final.read_bytes() == payload and len(requests) == 1


def test_interrupted_first_use_discards_uncertain_stage(tmp_path, downloader):
    file = distribution("item", b"finished source", pinned=False)
    lock = locked(file)
    dispatch, requests = downloader

    def interrupted(archive, *_):
        archive.write_bytes(b"unfinished")
        fetcher._control(archive).write_bytes(b"checkpoint")
        raise KeyboardInterrupt

    dispatch[file["url"]] = interrupted
    with pytest.raises(KeyboardInterrupt):
        install(lock, tmp_path, pin=True, commit=lambda _: pytest.fail("wrote an uncertain pin"))
    assert "checksum" not in file and not (tmp_path / file["path"]).exists()

    def retry(archive, *_):
        assert not archive.exists() and not fetcher._control(archive).exists()
        archive.write_bytes(b"finished source")

    dispatch[file["url"]] = retry
    install(lock, tmp_path, pin=True, commit=lambda _: None)
    assert requests[0] == requests[1]
    assert (tmp_path / file["path"]).read_bytes() == b"finished source"


def test_project_guard_serializes_pin_and_restore(tmp_path, downloader):
    file = distribution("item", b"archive", pinned=False)
    lock = locked(file)
    dispatch, requests = downloader
    dispatch[file["url"]] = b"archive"
    commits = []
    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(install, lock, tmp_path, pin=True, commit=commits.append) for _ in range(2)]
        for future in futures:
            future.result()
    assert len(requests) == 1 and len(commits) == 1
    assert file["checksum"] == checksum(b"archive")


def test_signed_url_reaches_aria_only_through_private_input(tmp_path, monkeypatch):
    signed = "https://archive.example/payload?signature=private"
    stage = tmp_path / "item.download"

    class Process:
        returncode = 3

        def __init__(self, args, **kwargs):
            assert signed not in " ".join(args)
            assert "--input-file=-" in args
            assert kwargs["stdin"] == fetcher.subprocess.PIPE
            assert kwargs["stdout"] == kwargs["stderr"] == fetcher.subprocess.DEVNULL

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def communicate(self, input=None, **_):
            assert input == f"{signed}\n  out={stage.name}\n".encode()

    monkeypatch.setattr(fetcher.subprocess, "Popen", Process)
    with pytest.raises(DataError, match="aria2c status 3") as error:
        fetcher._download(signed, stage, {"path": "payload"}, threading.Event())
    assert "signature" not in str(error.value) and list(tmp_path.iterdir()) == []


@pytest.mark.skipif(not shutil.which("aria2c"), reason="aria2c executable not installed")
def test_real_aria_preserves_gzip_members_and_empty_files(tmp_path):
    bodies = {"archive.gz": gzip.compress(b"first") + gzip.compress(b"second"), "empty": b""}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            name = self.path.strip("/")
            payload = bodies[name]
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            if name.endswith(".gz"):
                self.send_header("Content-Encoding", "gzip")
            self.end_headers()
            self.wfile.write(payload)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        with ThreadPoolExecutor(1) as background:
            background.submit(server.serve_forever)
            try:
                files = []
                for name, payload in bodies.items():
                    file = distribution(name, payload, pinned=False)
                    file["url"] = f"http://127.0.0.1:{server.server_port}/{name}"
                    files.append(file)
                install(locked(*files), tmp_path, pin=True, commit=lambda _: None)
                for file in files:
                    contents = bodies[file["member"]]
                    assert (tmp_path / file["path"]).read_bytes() == contents
                    assert file["checksum"] == checksum(contents)
            finally:
                server.shutdown()


@pytest.mark.skipif(os.name == "nt" or not shutil.which("aria2c"), reason="requires POSIX signals and aria2c")
def test_real_interrupt_keeps_lock_unchanged_and_restarts_first_use(tmp_path):
    first_chunk = threading.Event()
    finish_request = threading.Event()
    ranges = []
    wire = b"a" * 20_000

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            ranges.append(self.headers.get("Range"))
            self.send_response(200)
            self.send_header("Content-Length", str(len(wire)))
            self.end_headers()
            self.wfile.write(wire[:1000])
            self.wfile.flush()
            first_chunk.set()
            if finish_request.wait(timeout=10):
                try:
                    self.wfile.write(wire[1000:])
                except BrokenPipeError:
                    pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        with ThreadPoolExecutor(1) as background:
            background.submit(server.serve_forever)
            try:
                uri = f"http://127.0.0.1:{server.server_port}/item"
                file = {"path": "data/item/item"}
                lock = locked(item={"category": "url", "spec": {"url": uri}, "files": [file]})
                snapshot = json.dumps(lock).encode()
                (tmp_path / "mona.lock").write_bytes(snapshot)
                (tmp_path / "mona.toml").write_text(f'version=3\n[url.item]\nurl="{uri}"\n')
                arguments = [sys.executable, "-c", "from mona.cli import main; raise SystemExit(main())", "install", "--pin"]
                env = {**os.environ, "PYTHONPATH": str(Path(fetcher.__file__).resolve().parents[1])}
                with subprocess.Popen(arguments, cwd=tmp_path, env=env, stderr=subprocess.PIPE) as process:
                    if not first_chunk.wait(timeout=5):
                        process.kill()
                        _, error = process.communicate(timeout=5)
                        pytest.fail(f"Transfer never started: {error!r}")
                    process.send_signal(signal.SIGINT)
                    _, error = process.communicate(timeout=5)
                assert process.returncode == 130 and b"remaining unpinned files" in error
                assert (tmp_path / "mona.lock").read_bytes() == snapshot
                final = tmp_path / file["path"]
                assert not final.exists()
                finish_request.set()
                subprocess.run(arguments, cwd=tmp_path, env=env, check=True, timeout=5)
                assert ranges == [None, None]
                assert final.read_bytes() == wire
            finally:
                finish_request.set()
                server.shutdown()


@pytest.mark.skipif(not shutil.which("aria2c"), reason="aria2c executable not installed")
def test_real_aria_pinned_http_range_resume(tmp_path):
    wire = b"0123456789abcdef" * (256 * 1024)
    received = 2 * 1024 * 1024
    requests = []
    available = False

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            header = self.headers.get("Range")
            requests.append((available, header))
            if len(requests) == 1:
                self.send_response(200)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(len(wire)))
                self.end_headers()
                self.wfile.write(wire[:received])
                return
            if not available:
                self.send_error(404)
                return
            start, end = 0, len(wire) - 1
            if header:
                first, last = header.removeprefix("bytes=").split("-")
                start = int(first)
                if last:
                    end = int(last)
            self.send_response(206 if header else 200)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            if header:
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(wire)}")
            self.end_headers()
            try:
                self.wfile.write(wire[start:end + 1])
            except (BrokenPipeError, ConnectionResetError):
                pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        with ThreadPoolExecutor(1) as background:
            background.submit(server.serve_forever)
            try:
                file = distribution("sequence.fa.gz", wire)
                file["url"] = f"http://127.0.0.1:{server.server_port}/sequence.fa.gz"
                with pytest.raises(DataError, match="aria2c"):
                    install(locked(file), tmp_path)
                assert list((tmp_path / ".mona").glob("*.aria2"))
                assert not (tmp_path / file["path"]).exists()
                available = True
                install(locked(file), tmp_path)
                assert any(ok and header and header.startswith(f"bytes={received}-") for ok, header in requests)
                assert (tmp_path / file["path"]).read_bytes() == wire
            finally:
                server.shutdown()
