from __future__ import annotations

import hashlib
import json
import os
import socket
import socketserver
import ssl
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from mona.contracts.common import ExecutionPolicy
from mona.contracts.diagnostics import ErrorCode
from mona.contracts.sources import (
    ChecksumEvidence,
    DistributionEvidence,
    EvidenceBasis,
    TransportLocation,
)
from mona.contracts.storage import Transfer, TransferRequest, TransferStatus
from mona.core.models import BsdChecksum, Content, Source
from mona.storage import transfer as transfer_module
from mona.storage.budget import OperationBudget
from mona.storage.service import StorageService
from mona.storage.transfer import TransferEngine, verify_staged
from mona.transport import RetryPolicy


class NoDelay(RetryPolicy):
    def pause(self, delay):
        pass


@pytest.fixture
def bodies():
    data = json.loads((Path(__file__).parents[1] / "fixtures/storage/transfer/bodies.json").read_text())
    return {name: entry["byte"].encode() * entry["size"] for name, entry in data.items()}


@contextmanager
def http_server(handler):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            handler(self)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=.02), daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join(timeout=2)


def respond(handler, data, *, status=200, declared=None, tag=None, content_range=None, cut=False,
            chunked=False):
    handler.send_response(status)
    if chunked:
        handler.send_header("Transfer-Encoding", "chunked")
    else:
        handler.send_header("Content-Length", str(len(data) if declared is None else declared))
    if tag is not None:
        handler.send_header("ETag", tag)
    if content_range is not None:
        handler.send_header("Content-Range", content_range)
    handler.end_headers()
    try:
        if chunked:
            handler.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n0\r\n\r\n")
        else:
            handler.wfile.write(data)
        handler.wfile.flush()
    except (BrokenPipeError, ConnectionResetError):
        pass
    if cut:
        handler.close_connection = True
        handler.connection.shutdown(socket.SHUT_WR)


def request(tmp_path, key, url, *, expected=None, evidence=None, source=None, public_only=False):
    return TransferRequest(
        key, source or Source("example", "TEST1", "v1", "member.bin"), (TransportLocation(url),),
        tmp_path / key, None if expected is None else Content.from_bytes(expected),
        DistributionEvidence() if evidence is None else evidence, public_only,
    )


def engine(*, retries=0, timeout=3):
    return TransferEngine(retries=retries, retry=NoDelay(), timeout=timeout)


def test_preflight_rejects_899_before_network_and_900_runs_in_parallel(tmp_path, bodies, monkeypatch):
    called = []
    parallel = threading.Barrier(2)

    def handle(handler):
        key = handler.path[1:]
        called.append(key)
        parallel.wait(timeout=3)
        respond(handler, bodies[key])

    with http_server(handle) as base:
        batch = tuple(request(tmp_path, key, f"{base}/{key}", expected=bodies[key]) for key in ("D", "E"))
        transfer = engine()
        assert isinstance(transfer, Transfer)
        with monkeypatch.context() as patch:
            def forbidden(*_args, **_kwargs):
                pytest.fail("over-budget batch opened a connection")
            patch.setattr(socket, "create_connection", forbidden)
            out = transfer.acquire(batch, policy=ExecutionPolicy(max_download_bytes=899), budget=OperationBudget(899))
        assert {result.diagnostics[0].code for result in out} == {ErrorCode.BUDGET_EXCEEDED}
        assert called == []
        budget = OperationBudget(900)
        out = transfer.acquire(batch, policy=ExecutionPolicy(max_download_bytes=900, concurrency=2), budget=budget)
    assert [result.status for result in out] == [TransferStatus.COMPLETE] * 2
    assert sorted(called) == ["D", "E"]
    assert budget.consumed_bytes == 900
    assert [(tmp_path / key).read_bytes() for key in ("D", "E")] == [bodies["D"], bodies["E"]]


def test_offline_or_disabled_or_unknown_size_never_reaches_dns_or_network(tmp_path, monkeypatch):
    def forbidden(*_args, **_kwargs):
        pytest.fail("network or DNS call")

    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    item = request(tmp_path, "download", "https://example.org/test")
    transfer = engine()
    for policy, budget, error in (
        (ExecutionPolicy(offline=True), OperationBudget(), ErrorCode.OFFLINE),
        (ExecutionPolicy(allow_download=False), OperationBudget(), ErrorCode.DOWNLOAD_DISABLED),
        (ExecutionPolicy(max_download_bytes=100), OperationBudget(), ErrorCode.UNKNOWN_SIZE),
        (ExecutionPolicy(), OperationBudget(100), ErrorCode.UNKNOWN_SIZE),
    ):
        (result,) = transfer.acquire([item], policy=policy, budget=budget)
        assert result.diagnostics[0].code is error
        assert result.received_bytes == 0
    assert transfer.acquire([], policy=ExecutionPolicy(offline=True), budget=OperationBudget()) == ()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("same_operation", [True, False])
def test_safe_resume_preserves_completed_sibling_and_charges_only_received(tmp_path, bodies, same_operation):
    data = bodies["interrupted"]
    calls = []

    def handle(handler):
        if urlsplit(handler.path).path == "/sibling":
            respond(handler, bodies["D"])
            return
        calls.append((handler.headers.get("Range"), handler.headers.get("If-Range")))
        if len(calls) == 1:
            respond(handler, data[:30], declared=100, tag='"first"', cut=True)
        else:
            respond(handler, data[30:], status=206, tag='"first"', content_range="bytes 30-99/100")

    with http_server(handle) as base:
        item = request(tmp_path, "item", f"{base}/body?token=fixture-secret", expected=data)
        sibling = request(tmp_path, "sibling", f"{base}/sibling", expected=bodies["D"])
        budget = OperationBudget(500)
        policy = ExecutionPolicy(max_download_bytes=500)
        result, complete = engine(retries=int(same_operation)).acquire([item, sibling], policy=policy, budget=budget)
        assert complete.status is TransferStatus.COMPLETE
        assert sibling.staging_path.read_bytes() == bodies["D"]
        if not same_operation:
            assert result.status is TransferStatus.INTERRUPTED
            assert result.received_bytes == 30
            assert not item.staging_path.exists()
            (partial,) = tmp_path.glob("*.part")
            assert partial.read_bytes() == data[:30]
            assert partial.stat().st_mode & 0o777 == 0o600
            (metadata,) = tmp_path.glob("*.json")
            assert "fixture-secret" not in metadata.read_text()
            (result,) = engine().acquire([item], policy=policy, budget=OperationBudget(100))
            assert result.received_bytes == 70
        else:
            assert result.received_bytes == 100
            assert budget.consumed_bytes == 500
    assert result.status is TransferStatus.COMPLETE
    assert item.staging_path.read_bytes() == data
    assert calls == [(None, None), ("bytes=30-", '"first"')]
    assert list(tmp_path.glob("*.part")) == list(tmp_path.glob("*.json")) == []


@pytest.mark.parametrize("limit", [129, 130])
def test_missing_validator_restarts_and_charges_full_retry(tmp_path, bodies, limit):
    data = bodies["interrupted"]
    calls = []

    def handle(handler):
        calls.append(handler.headers.get("Range"))
        if len(calls) == 1:
            respond(handler, data[:30], declared=100, tag='W/"weak"', cut=True)
        else:
            respond(handler, data)

    with http_server(handle) as base:
        item = request(tmp_path, "item", f"{base}/item", expected=data)
        budget = OperationBudget(limit)
        (result,) = engine(retries=1).acquire([item], policy=ExecutionPolicy(max_download_bytes=limit), budget=budget)
    assert calls == [None, None]
    if limit == 129:
        assert result.diagnostics[0].code is ErrorCode.BUDGET_EXCEEDED
        assert result.received_bytes == budget.consumed_bytes == 30
        assert not item.staging_path.exists()
    else:
        assert result.received_bytes == budget.consumed_bytes == 130
        assert item.staging_path.read_bytes() == data


def test_etag_changed_on_partial_response_never_concatenates_versions(tmp_path, bodies):
    old, new = bodies["interrupted"], bodies["replacement"]
    calls = []

    def handle(handler):
        calls.append(handler.headers.get("Range"))
        if len(calls) == 1:
            respond(handler, old[:30], declared=100, tag='"old"', cut=True)
        elif len(calls) == 2:
            respond(handler, new[30:], status=206, content_range="bytes 30-99/100", tag='"new"')
        else:
            respond(handler, new, tag='"new"')

    with http_server(handle) as base:
        item = request(tmp_path, "item", f"{base}/item", expected=new)
        budget = OperationBudget(130)
        (result,) = engine(retries=2).acquire([item], policy=ExecutionPolicy(), budget=budget)
    assert calls == [None, "bytes=30-", None]
    assert result.received_bytes == budget.consumed_bytes == 130
    assert verify_staged(item.staging_path, item) == result.content == Content.from_bytes(new)


@pytest.mark.parametrize("chunked,received", [(False, 0), (True, 101)])
def test_oversize_response_stops_before_publishing(tmp_path, chunked, received):
    def handle(handler):
        respond(handler, b"x" * 500, chunked=chunked)

    with http_server(handle) as base:
        item = request(tmp_path, "item", f"{base}/oversized", expected=b"x" * 100)
        budget = OperationBudget(100)
        (result,) = engine().acquire([item], policy=ExecutionPolicy(), budget=budget)
    assert result.status is TransferStatus.FAILED
    assert result.received_bytes == budget.consumed_bytes == received
    assert not item.staging_path.exists()


def test_unknown_opt_in_is_bounded_for_chunked_body(tmp_path):
    with http_server(lambda handler: respond(handler, b"x" * 500, chunked=True)) as base:
        item = request(tmp_path, "item", f"{base}/unknown")
        budget = OperationBudget(100, allow_unknown_size=True)
        (result,) = engine().acquire([item], policy=ExecutionPolicy(max_download_bytes=100, allow_unknown_size=True),
                                     budget=budget)
    assert result.diagnostics[0].code is ErrorCode.BUDGET_EXCEEDED
    assert result.received_bytes == budget.consumed_bytes == 101
    assert not item.staging_path.exists()


def test_upstream_checksum_is_measured_even_for_pinned_content(tmp_path, bodies):
    data = bodies["D"]
    with http_server(lambda handler: respond(handler, data)) as base:
        correct = ChecksumEvidence("md5", hashlib.md5(data, usedforsecurity=False).hexdigest(),
                                   EvidenceBasis.CURRENT_UPSTREAM)
        incorrect = replace(correct, checksum="0" * 32)
        batch = (
            request(tmp_path, "good", f"{base}/D", expected=data,
                    evidence=DistributionEvidence(checksums=(correct,))),
            request(tmp_path, "bad", f"{base}/D", expected=data,
                    evidence=DistributionEvidence(checksums=(incorrect,))),
        )
        first, second = engine().acquire(batch, policy=ExecutionPolicy(), budget=OperationBudget(800))
    assert first.content == Content.from_bytes(data)
    assert second.diagnostics[0].code is ErrorCode.CONTENT_MISMATCH
    assert batch[0].staging_path.read_bytes() == data
    assert not batch[1].staging_path.exists()


def test_duplicate_content_downloads_once_without_linking_outputs(tmp_path, bodies):
    data = bodies["D"]
    calls = []

    def handle(handler):
        calls.append(handler.path)
        respond(handler, data)

    with http_server(handle) as base:
        batch = tuple(request(tmp_path, key, f"{base}/D", expected=data) for key in ("first", "second"))
        budget = OperationBudget(400)
        results = engine().acquire(batch, policy=ExecutionPolicy(), budget=budget)
    assert calls == ["/D"]
    assert [result.received_bytes for result in results] == [400, 0]
    assert all(result.status is TransferStatus.COMPLETE for result in results)
    assert batch[0].staging_path.stat().st_ino != batch[1].staging_path.stat().st_ino
    batch[0].staging_path.write_bytes(b"changed")
    assert batch[1].staging_path.read_bytes() == data


def test_interrupted_resume_rehashes_and_rejects_altered_prefix(tmp_path, bodies):
    data = bodies["interrupted"]
    calls = []

    def handle(handler):
        calls.append(handler.headers.get("Range"))
        if len(calls) == 1:
            respond(handler, data[:30], declared=100, tag='"same"', cut=True)
        else:
            respond(handler, data, tag='"same"')

    with http_server(handle) as base:
        item = request(tmp_path, "item", f"{base}/body", expected=data)
        (failure,) = engine().acquire([item], policy=ExecutionPolicy(), budget=OperationBudget())
        assert failure.status is TransferStatus.INTERRUPTED
        (partial,) = tmp_path.glob("*.part")
        partial.write_bytes(b"b" * 30)
        (success,) = engine().acquire([item], policy=ExecutionPolicy(), budget=OperationBudget())
    assert calls == [None, None]
    assert success.content == Content.from_bytes(data)


def test_staging_rejects_symlink_destinations_without_modifying_targets(tmp_path):
    target = tmp_path / "target"
    target.write_bytes(b"local")
    parent = tmp_path / "internal"
    parent.mkdir()
    alias = tmp_path / "external-link"
    alias.symlink_to(parent, target_is_directory=True)
    item = request(alias, "item", "https://example.org/", expected=b"network")
    other = request(tmp_path, "output", "https://example.org/", expected=b"remote")
    other.staging_path.symlink_to(target)
    results = engine().acquire([item, other], policy=ExecutionPolicy(), budget=OperationBudget())
    assert [result.status for result in results] == [TransferStatus.FAILED] * 2
    assert target.read_bytes() == b"local"
    assert list(parent.iterdir()) == []
    assert other.staging_path.is_symlink()


def test_concurrent_processes_publish_one_complete_staging_file(tmp_path, bodies):
    data = bodies["D"]
    started = threading.Event()
    release = threading.Event()
    calls = []

    def handle(handler):
        calls.append(handler.path)
        started.set()
        assert release.wait(timeout=5)
        respond(handler, data)

    script = '''
import json
import sys
from pathlib import Path
from mona.contracts.common import ExecutionPolicy
from mona.contracts.sources import TransportLocation
from mona.contracts.storage import TransferRequest
from mona.core.models import Content, Source
from mona.storage.budget import OperationBudget
from mona.storage.transfer import TransferEngine
item = TransferRequest('item', Source('example', 'TEST1', 'v1', 'member.bin'),
                       (TransportLocation(sys.argv[1]),), Path(sys.argv[2]), Content.from_bytes(b'd' * 400))
(result,) = TransferEngine().acquire([item], policy=ExecutionPolicy(), budget=OperationBudget(400))
print(json.dumps({
    "status": result.status.value,
    "received_bytes": result.received_bytes,
    "diagnostics": [diagnostic.to_dict() for diagnostic in result.diagnostics],
}))
'''
    output = tmp_path / "item"
    environment = dict(os.environ, PYTHONPATH=str(Path(__file__).parents[2] / "src"))
    with http_server(handle) as base:
        cmd = [sys.executable, "-c", script, f"{base}/D", str(output)]
        first = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True, env=environment)
        second = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True, env=environment)
        try:
            assert started.wait(timeout=5)
            assert not output.exists()
            release.set()
            output_lines = [child.communicate(timeout=5)[0] for child in (first, second)]
            assert all(child.returncode == 0 for child in (first, second))
        finally:
            release.set()
            for child in (first, second):
                if child.poll() is None:
                    child.kill()
                    child.wait()
    reports = [json.loads(line) for line in output_lines]
    assert calls == ["/D"], reports
    assert sorted(
        (report["status"], report["received_bytes"]) for report in reports
    ) == [("complete", 0), ("complete", 400)], reports
    assert output.read_bytes() == data


def test_timeout_returns_interrupted_without_publishing(tmp_path):
    def handle(handler):
        time.sleep(.2)
        respond(handler, b"x")

    with http_server(handle) as base:
        item = request(tmp_path, "item", f"{base}/timeout", expected=b"x")
        (result,) = engine(timeout=.05).acquire([item], policy=ExecutionPolicy(), budget=OperationBudget())
    assert result.status is TransferStatus.INTERRUPTED
    assert result.received_bytes == 0
    assert not item.staging_path.exists()


@pytest.mark.parametrize("target", ["http://127.0.0.1/", "http://169.254.169.254/", "ftp://example.org/"])
def test_external_redirect_cannot_bypass_destination_checks(tmp_path, monkeypatch, target):
    paths = []
    connections = []
    public_ip = "93.184.216.34"
    original_create = socket.create_connection
    original_resolver = socket.getaddrinfo

    def handle(handler):
        paths.append(handler.path)
        handler.send_response(302)
        handler.send_header("Location", target)
        handler.send_header("Content-Length", "0")
        handler.end_headers()

    with http_server(handle) as base:
        port = int(base.rsplit(":", 1)[1])

        def resolve(host, resolved_port, *args, **kwargs):
            if host == "example.org":
                return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (public_ip, resolved_port))]
            return original_resolver(host, resolved_port, *args, **kwargs)

        def connect(address, *args, **kwargs):
            connections.append(address)
            assert address == (public_ip, port)
            return original_create(("127.0.0.1", port), *args, **kwargs)

        monkeypatch.setattr(socket, "getaddrinfo", resolve)
        monkeypatch.setattr(socket, "create_connection", connect)
        item = request(tmp_path, "item", f"http://example.org:{port}/redirect", expected=b"x")
        (result,) = engine().acquire([item], policy=ExecutionPolicy(), budget=OperationBudget())
    assert connections == [(public_ip, port)]
    assert paths == ["/redirect"]
    assert result.diagnostics[0].code is ErrorCode.SOURCE_UNAVAILABLE


def test_dns_results_are_checked_before_a_connection_is_opened(tmp_path, monkeypatch):
    def resolve(host, port, **kwargs):
        assert host == "example.org"
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("10.0.0.2", port))]

    def connect(*_args, **_kwargs):
        pytest.fail("untrusted DNS result was used")

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(socket, "create_connection", connect)
    item = request(tmp_path, "item", "https://example.org/item", expected=b"x")
    (result,) = engine().acquire([item], policy=ExecutionPolicy(), budget=OperationBudget())
    assert result.diagnostics[0].code is ErrorCode.SOURCE_UNAVAILABLE


def test_signed_locations_and_redirects_do_not_appear_in_diagnostics_or_logs(tmp_path, caplog):
    secret = "fixture-secret-valid-only-in-memory"
    calls = []

    def handle(handler):
        calls.append(handler.path)
        if handler.path.startswith("/start"):
            handler.send_response(302)
            handler.send_header("Location", f"/signed/{secret}?token={secret}")
            handler.send_header("Content-Length", "0")
            handler.end_headers()
        else:
            respond(handler, secret.encode(), status=404)

    caplog.set_level("DEBUG")
    with http_server(handle) as base:
        item = request(tmp_path, "item", f"{base}/start?token={secret}", expected=b"x")
        (result,) = engine().acquire([item], policy=ExecutionPolicy(), budget=OperationBudget())
    assert len(calls) == 2
    assert all(secret in call for call in calls)
    assert result.diagnostics[0].code is ErrorCode.SOURCE_UNAVAILABLE
    assert secret not in repr(item)
    assert secret not in repr(result)
    assert secret not in caplog.text
    assert result.received_bytes == 0


@pytest.mark.parametrize("url,anonymous", [("https://example.org/?token=secret", True),
                                             ("https://example.org/item", False),
                                             ("http://127.0.0.1/item", True),
                                             ("https://name:secret@example.org/item", True),
                                             ("ftp://example.org/item%0D%0A", True)])
def test_public_transfer_rejects_non_anonymous_or_unsafe_location_before_dns(tmp_path, monkeypatch, url, anonymous):
    def forbidden(*_args, **_kwargs):
        pytest.fail("unsafe location opened a connection or performed DNS")

    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    item = request(tmp_path, "item", url, expected=b"x", public_only=True)
    item = replace(item, locations=(TransportLocation(url, anonymous=anonymous),))
    (result,) = engine().acquire([item], policy=ExecutionPolicy(), budget=OperationBudget())
    assert result.diagnostics[0].code is ErrorCode.SOURCE_UNAVAILABLE


@contextmanager
def ftp_server(payload, commands, *, size=None):
    class Handler(socketserver.StreamRequestHandler):
        def reply(self, message):
            self.wfile.write(f"{message}\r\n".encode())
            self.wfile.flush()

        def handle(self):
            self.reply("220 Fixture")
            pasv = None
            try:
                while line := self.rfile.readline():
                    command = line.decode().strip()
                    commands.append(command)
                    if command.startswith("USER "):
                        self.reply("331 Anonymous password")
                    elif command.startswith("PASS ") or command == "TYPE I":
                        self.reply("200 Accepted")
                    elif command.startswith("SIZE "):
                        self.reply(f"213 {size}" if size is not None else "502 Size unavailable")
                    elif command == "PASV":
                        pasv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                        pasv.bind(("127.0.0.1", 0))
                        pasv.listen()
                        pasv.settimeout(3)
                        port = pasv.getsockname()[1]
                        self.reply(f"227 Entering Passive Mode (169,254,169,254,{port // 256},{port % 256})")
                    elif command.startswith("RETR "):
                        self.reply("150 Starting fixture")
                        with pasv.accept()[0] as data:
                            data.sendall(payload)
                        self.reply("226 Complete")
                    else:
                        self.reply("502 Unknown command")
            finally:
                if pasv is not None:
                    pasv.close()

    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=.02), daemon=True)
        thread.start()
        try:
            yield f"ftp://127.0.0.1:{server.server_address[1]}"
        finally:
            server.shutdown()
            thread.join(timeout=2)


@pytest.mark.parametrize("declared,expected", [(400, 400), (400, 399), (None, 400)])
def test_ftp_streams_and_ignores_the_pasv_address(tmp_path, monkeypatch, declared, expected):
    data = b"x" * 400
    commands = []
    original_create = socket.create_connection

    def local_only(address, *args, **kwargs):
        assert address[0] == "127.0.0.1"
        return original_create(address, *args, **kwargs)

    monkeypatch.setattr(socket, "create_connection", local_only)
    with ftp_server(data, commands, size=declared) as base:
        item = request(tmp_path, "item", f"{base}/folder/a%252Fb", expected=b"x" * expected)
        budget = OperationBudget(expected)
        (result,) = engine().acquire([item], policy=ExecutionPolicy(), budget=budget)
    if declared == expected or declared is None:
        assert result.status is TransferStatus.COMPLETE
        assert item.staging_path.read_bytes() == data
        assert budget.consumed_bytes == 400
        assert "RETR /folder/a%2Fb" in commands
    else:
        assert result.diagnostics[0].code is ErrorCode.CONTENT_MISMATCH
        assert budget.consumed_bytes == 0
        assert not any(command.startswith("RETR") for command in commands)
        assert not item.staging_path.exists()


@pytest.mark.parametrize("redirect_scheme,successful", [("https", True), ("http", False)])
def test_public_https_can_follow_anonymous_signed_redirect_without_forwarding_auth(
    tmp_path, monkeypatch, caplog, redirect_scheme, successful,
):
    secret = "fixture-secret-from-anonymous-server"
    hosts = {"example.org": "93.184.216.34", "downloads.example.net": "93.184.216.35"}
    create_connection = socket.create_connection
    original_resolver = socket.getaddrinfo
    seen = []
    tls_hostnames = []

    class FixtureTLS:
        def wrap_socket(self, stream, *, server_hostname):
            tls_hostnames.append(server_hostname)
            return stream

    def handle(handler):
        assert all(name not in handler.headers for name in ("Authorization", "Proxy-Authorization", "Cookie",
                                                            "Referer", "If-Range"))
        seen.append((handler.headers["Host"], handler.path))
        if handler.path == "/public":
            handler.send_response(302)
            handler.send_header("Location", f"{redirect_scheme}://downloads.example.net:{port}/store?token={secret}")
            handler.send_header("Set-Cookie", f"token={secret}")
            handler.send_header("Content-Length", "0")
            handler.end_headers()
        else:
            respond(handler, b"x")

    def resolve(host, requested_port, *args, **kwargs):
        if host in hosts:
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (hosts[host], requested_port))]
        return original_resolver(host, requested_port, *args, **kwargs)

    def connect(address, *args, **kwargs):
        assert address in {(host, port) for host in hosts.values()}
        return create_connection(("127.0.0.1", port), *args, **kwargs)

    caplog.set_level("DEBUG")
    monkeypatch.setenv("HTTPS_PROXY", "https://proxy-user:proxy-secret@example.com:80/")
    with http_server(handle) as base:
        port = int(base.rsplit(":", 1)[1])
        monkeypatch.setattr(ssl, "create_default_context", FixtureTLS)
        monkeypatch.setattr("mona.transport._anonymous_tls", FixtureTLS)
        monkeypatch.setattr(socket, "getaddrinfo", resolve)
        monkeypatch.setattr(socket, "create_connection", connect)
        item = request(tmp_path, "item", f"https://example.org:{port}/public", expected=b"x", public_only=True)
        (result,) = engine().acquire([item], policy=ExecutionPolicy(), budget=OperationBudget())
    assert seen[0] == (f"example.org:{port}", "/public")
    if successful:
        assert item.staging_path.read_bytes() == b"x"
        assert seen[1:] == [(f"downloads.example.net:{port}", f"/store?token={secret}")]
        assert tls_hostnames == ["example.org", "downloads.example.net"]
    else:
        assert result.diagnostics[0].code is ErrorCode.SOURCE_UNAVAILABLE
        assert len(seen) == 1
        assert tls_hostnames == ["example.org"]
    assert secret not in caplog.text
    assert secret not in repr(result)
    assert "proxy-secret" not in caplog.text


@pytest.mark.parametrize("concrete", [True, False])
def test_independent_engines_share_policy_limit_through_one_budget(tmp_path, bodies, concrete):
    class WrappedBudget:
        def __init__(self):
            self.inner = OperationBudget()

        @property
        def consumed_bytes(self):
            return self.inner.consumed_bytes

        def reserve(self, size):
            return self.inner.reserve(size)

    # Keep any initial bodies available concurrently while both batches establish policy.
    delivered = threading.Event()
    release = threading.Event()
    data = bodies["D"]

    def handle(handler):
        handler.send_response(200)
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        delivered.set()
        assert release.wait(timeout=3)
        try:
            handler.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    budget = OperationBudget() if concrete else WrappedBudget()
    policy = ExecutionPolicy(max_download_bytes=400)
    with http_server(handle) as base, ThreadPoolExecutor(2) as pool:
        def fetch(name):
            item = request(tmp_path, name, f"{base}/{name}", expected=data)
            return engine().acquire([item], policy=policy, budget=budget)[0]

        first = pool.submit(fetch, "first")
        assert delivered.wait(timeout=3)
        second = pool.submit(fetch, "second")
        try:
            assert second.result(timeout=3).diagnostics[0].code is ErrorCode.BUDGET_EXCEEDED
        finally:
            release.set()
        assert first.result(timeout=3).status is TransferStatus.COMPLETE
        assert fetch("later").diagnostics[0].code is ErrorCode.BUDGET_EXCEEDED
    assert budget.consumed_bytes == 400


def test_historical_checksum_does_not_pin_a_mutable_location(tmp_path):
    current = b"current bytes"
    historical = ChecksumEvidence("sha256", Content.from_bytes(b"old bytes").sha256, EvidenceBasis.HISTORICAL_RECORD)
    with http_server(lambda handler: respond(handler, current)) as base:
        item = request(tmp_path, "item", f"{base}/mutable",
                       evidence=DistributionEvidence(size=len(current), checksums=(historical,)))
        (result,) = engine().acquire([item], policy=ExecutionPolicy(), budget=OperationBudget())
    assert result.content == Content.from_bytes(current)


def test_verify_same_file_against_independent_variant_checksums(tmp_path, monkeypatch):
    data = b"shared"
    expected = Content.from_bytes(data)
    path = tmp_path / "source"
    path.write_bytes(data)
    md5 = ChecksumEvidence("md5", hashlib.md5(data, usedforsecurity=False).hexdigest(), EvidenceBasis.CURRENT_UPSTREAM)
    sha512 = ChecksumEvidence("sha512", hashlib.sha512(data).hexdigest(), EvidenceBasis.CURRENT_UPSTREAM)
    matches = request(tmp_path, "matches", "https://example.org/b", expected=data,
                      evidence=DistributionEvidence(checksums=(md5, sha512)))
    differs = request(tmp_path, "differs", "https://example.org/a", expected=data,
                      evidence=DistributionEvidence(checksums=(replace(md5, checksum="0" * 32),)))
    original = transfer_module._read_once
    reads = []

    def measure(stream, requirement):
        reads.append(stream.name)
        return original(stream, requirement)

    monkeypatch.setattr(transfer_module, "_read_once", measure)
    storage = StorageService()
    assert storage.evidence_from_pin(matches, content=expected) is None
    assert storage.evidence_from_pin(replace(matches, evidence=DistributionEvidence()), content=expected) is True
    assert storage.evidence_from_pin(matches, content=Content.from_bytes(b"change")) is False
    assert not reads
    assert storage.verify_evidence(path, (differs, matches), expected=expected) == (False, True)
    assert len(reads) == 1


@pytest.mark.parametrize("checksum,status", [(16839, TransferStatus.COMPLETE), (16840, TransferStatus.FAILED)])
def test_bsd_checksum_is_enforced_even_with_matching_sha256(tmp_path, checksum, status):
    payload = bytes(range(256)) * 8 + b"tail"
    # GNU sum -r gives 16839 and three 1 KiB blocks.
    bsd = BsdChecksum(checksum, 3)
    evidence = DistributionEvidence(len(payload), bsd_checksum=bsd)
    source = Source("ensembl", "GCA_123456789.1", "fasta", "genome.fa", bsd_checksum=bsd)
    with http_server(lambda handler: respond(handler, payload)) as base:
        transfer = engine()
        item = request(tmp_path, "sum", base, expected=payload, source=source, evidence=evidence)
        result, = transfer.acquire((item,), policy=ExecutionPolicy(), budget=OperationBudget())
    assert result.status is status
    assert result.received_bytes == len(payload)
    if status is TransferStatus.COMPLETE:
        assert item.staging_path.read_bytes() == payload
    else:
        assert result.diagnostics[0].code is ErrorCode.CONTENT_MISMATCH
        assert not item.staging_path.exists()
