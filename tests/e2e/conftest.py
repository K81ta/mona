"""Isolated CLI and loopback archive infrastructure for end-to-end tests."""

from collections import Counter
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import urlsplit

import httpx
import pytest

from mona.application.context import Context
from mona.application.storage_commands import read_pool_specs
from mona.cli import main
from mona.storage.cache import PrivateCache
from mona.storage.external import ExternalRegistry
from mona.storage.service import StorageService
from mona.storage.transfer import TransferEngine
from mona.storage.transport import open_body
from mona.transport import PinnedHTTPConnection

_TEST_ORIGIN = "https://archive.example.org"


@dataclass
class Archive:
    url: str = _TEST_ORIGIN
    payloads: dict[str, bytes] = field(default_factory=dict)
    body_hosts: set[str] = field(default_factory=lambda: {"archive.example.org"})
    metadata_routes: dict[tuple[str, str, str], Callable[[httpx.Request], httpx.Response]] = field(default_factory=dict)
    metadata_replies: dict[tuple[str, str], httpx.Response] = field(default_factory=dict)
    lengths_unknown: set[str] = field(default_factory=set)
    body_calls: Counter = field(default_factory=Counter)
    body_barriers: dict = field(default_factory=dict)
    range_calls: list[tuple[str, str]] = field(default_factory=list)
    metadata_calls: Counter = field(default_factory=Counter)
    interrupted: dict[str, int] = field(default_factory=dict)
    ignore_range: set[str] = field(default_factory=set)
    server_port: int | None = None

    def reply(self, request: httpx.Request) -> httpx.Response:
        key = request.method, str(request.url)
        self.metadata_calls[key] += 1
        if key in self.metadata_replies:
            response = self.metadata_replies[key]
            return httpx.Response(
                response.status_code, headers=response.headers, content=response.content,
            )
        path = request.url.path
        route = request.method, request.url.host, path
        if route in self.metadata_routes:
            return self.metadata_routes[route](request)
        if request.method != "HEAD" or request.url.host not in self.body_hosts or path not in self.payloads:
            return httpx.Response(404)
        if path in self.lengths_unknown:
            return httpx.Response(405)
        return httpx.Response(200, headers={"Content-Length": str(len(self.payloads[path]))})

    @contextmanager
    def open_body(self, location, **options):
        request = urlsplit(location.url)
        if request.hostname not in self.body_hosts:
            raise AssertionError("Unexpected fixture body host")
        if options["public_only"]:
            target = f"https://{request.hostname}:{self.server_port}{request.path}"
        else:
            target = f"http://127.0.0.1:{self.server_port}{request.path}"
        body_hosts = self.body_hosts

        class FixtureTLS:
            def wrap_socket(self, stream, *, server_hostname):
                assert server_hostname in body_hosts
                return stream

        def loopback_connection(url, timeout, *, public_only, local_origin):
            assert url.port == self.server_port
            assert url.host in self.body_hosts if public_only else url == local_origin
            return PinnedHTTPConnection(url, ("127.0.0.1",), timeout, tls=FixtureTLS() if public_only else None)

        with open_body(replace(location, url=target), http_connection=loopback_connection, **options) as body:
            yield body


@pytest.fixture
def mona_origin():
    archive = Archive()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path
            archive.body_calls[path] += 1
            if path not in archive.payloads:
                self.send_error(404)
                return
            payload = archive.payloads[path]
            if path in archive.body_barriers:
                started, resume = archive.body_barriers[path]
                started.set()
                assert resume.wait(10)
            offset = 0
            validator = f'"fixture-{sha256(payload).hexdigest()}"'
            range_header = self.headers.get("Range")
            if range_header:
                archive.range_calls.append((path, range_header))
            if range_header and path not in archive.ignore_range and self.headers.get("If-Range") == validator:
                offset = int(range_header.removeprefix("bytes=").removesuffix("-"))
            self.send_response(206 if offset else 200)
            self.send_header("ETag", validator)
            self.send_header("Content-Length", str(len(payload) - offset))
            if offset:
                self.send_header("Content-Range", f"bytes {offset}-{len(payload) - 1}/{len(payload)}")
            self.end_headers()
            stop = archive.interrupted.pop(path, len(payload))
            try:
                self.wfile.write(payload[offset:stop])
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        archive.server_port = server.server_port
        runner = Thread(target=server.serve_forever)
        runner.start()
        try:
            yield archive
        finally:
            server.shutdown()
            runner.join()


@pytest.fixture
def mona_cli(mona_origin, tmp_path, capsys, monkeypatch):
    from json import loads

    for variable in ("HOME", "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME"):
        monkeypatch.setenv(variable, str(tmp_path / ("fixture-" + variable.lower())))
    cache = PrivateCache(tmp_path / "cache")
    registry_index = ExternalRegistry(tmp_path / "external.sqlite3")

    def run(*args, storage=None, pools=None, retries=0, json_mode=True):
        selected_storage = storage if storage is not None else StorageService(
            cache=cache, registrations=registry_index,
            pools=read_pool_specs() if pools is None else pools,
            transfer=TransferEngine(retries=retries, body_opener=mona_origin.open_body),
        )

        def context_factory(root):
            return Context(
                root, storage=selected_storage, provider_transport=httpx.MockTransport(mona_origin.reply),
                staging_root=tmp_path, approval_root=tmp_path / "approvals",
            )

        capsys.readouterr()
        exit_code = main([*(["--json"] if json_mode else []), *map(str, args)], context_factory=context_factory)
        captured = capsys.readouterr()
        if not json_mode:
            return exit_code, captured
        assert not captured.err, captured.err
        envelope = loads(captured.out)
        assert envelope["schema"] == "mona.cli/1"
        return exit_code, envelope

    run.cache = cache
    run.registrations = registry_index
    return run
