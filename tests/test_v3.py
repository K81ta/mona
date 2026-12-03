"""Acceptance tests for restoring and pinning project inputs."""

import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest


@pytest.fixture
def archive(tmp_path, monkeypatch):
    if not shutil.which("aria2c"):
        pytest.skip("aria2c executable not installed")
    monkeypatch.setenv("MONA_CACHE_DIR", str(tmp_path / "metadata-cache"))
    routes = {}
    downloads = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            downloads.append(self.path)
            if self.path not in routes:
                self.send_error(404)
                return
            body = routes[self.path]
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
            yield f"http://127.0.0.1:{server.server_port}", routes, downloads
        finally:
            server.shutdown()
            thread.join()


def _command(*args):
    # Run the package entry point with the same interpreter as the test suite.
    return [sys.executable, "-c", "from mona.cli import main; raise SystemExit(main())", *args]


def _environment():
    package = importlib.util.find_spec("mona")
    return dict(os.environ, PYTHONPATH=str(Path(package.origin).resolve().parents[1]))


def _run(directory, *args, code=0):
    result = subprocess.run(
        _command(*args), cwd=directory, encoding="utf-8", capture_output=True, timeout=45, check=False,
        env=_environment(),
    )
    assert result.returncode == code, (result.args, result.stdout, result.stderr)


@contextmanager
def _spawn(directory, *args):
    with subprocess.Popen(
        _command(*args), cwd=directory, encoding="utf-8", stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=_environment(),
    ) as process:
        try:
            yield process
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=5)


def _lock(project):
    return json.loads((project / "mona.lock").read_bytes())["datasets"]


def test_install_from_copied_manifest_and_lock(tmp_path, archive):
    base, routes, _ = archive
    routes["/assembly.fa"] = b">chr1\nACTG\n"
    author = tmp_path / "author"
    author.mkdir()
    local = "sample.dat"
    remote = "ref/genome.fa"
    (author / local).write_bytes(b"locally supplied bytes")
    _run(author, "init")
    _run(author, "add", "local", local, "--name", "sample")
    _run(author, "add", "url", base + "/assembly.fa", "--name", "assembly", "--out", remote)
    _run(author, "install", "--pin")

    reader = tmp_path / "reader"
    reader.mkdir()
    for filename in ("mona.toml", "mona.lock"):
        shutil.copy2(author / filename, reader / filename)
    shutil.copy2(author / local, reader / local)
    _run(reader, "install")

    for path in (local, remote):
        assert (reader / path).read_bytes() == (author / path).read_bytes()


def test_partial_pin_retries_only_the_failed_url(tmp_path, archive):
    base, routes, downloads = archive
    routes["/first.dat"] = b"first distribution"
    _run(tmp_path, "init")
    for name in ("first", "second"):
        _run(tmp_path, "add", "url", f"{base}/{name}.dat", "--name", name)

    _run(tmp_path, "install", "--pin", code=1)
    record = _lock(tmp_path)["first"]["files"][0]
    assert (tmp_path / record["path"]).read_bytes() == routes["/first.dat"]
    assert record["checksum"] == "sha256:" + hashlib.sha256(routes["/first.dat"]).hexdigest()

    routes["/second.dat"] = b"second distribution"
    downloads.clear()
    _run(tmp_path, "install", "--pin")
    assert downloads == ["/second.dat"]


def test_two_processes_pin_distinct_inputs(tmp_path, archive):
    base, routes, _ = archive
    names = ("first", "second")
    _run(tmp_path, "init")
    for name in names:
        routes[f"/{name}.dat"] = name.encode()
        _run(tmp_path, "add", "url", f"{base}/{name}.dat", "--name", name)

    with (
        _spawn(tmp_path, "install", "--pin", "--only", "first") as first,
        _spawn(tmp_path, "install", "--pin", "--only", "second") as second,
    ):
        for process in (first, second):
            stdout, stderr = process.communicate(timeout=45)
            assert process.returncode == 0, (process.args, stdout, stderr)

    assert set(_lock(tmp_path)) == set(names)
