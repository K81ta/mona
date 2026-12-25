"""Preserve HTTP transfer regressions using the v1 transport and real sockets."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event, Lock, get_ident

import pytest
from test_transfer import http_server, request, respond

from mona.contracts.common import ExecutionPolicy
from mona.contracts.diagnostics import ErrorCode
from mona.contracts.storage import TransferStatus
from mona.storage.budget import OperationBudget
from mona.storage.transfer import TransferEngine
from mona.transport import RetryPolicy


def transfer(engine, item):
    policy = ExecutionPolicy()
    return engine.acquire((item,), policy=policy, budget=OperationBudget())[0]


@pytest.mark.parametrize("status", [429, 502, 503, 504])
@pytest.mark.parametrize("recover", [True, False])
def test_retryable_status_reaches_the_configured_limit_without_leaking_redirect(
    tmp_path, status, recover
):
    private = "/file?sig=synthetic-runtime-token"
    calls = []

    def serve(handler):
        calls.append(handler.path)
        if handler.path == "/start":
            handler.send_response(302)
            handler.send_header("Location", private)
            handler.send_header("Content-Length", "0")
            handler.end_headers()
        else:
            assert handler.path == private
            if recover and calls.count(private) == 2:
                respond(handler, b"ok")
            else:
                respond(handler, b"", status=status)

    with http_server(serve) as origin:
        item = request(tmp_path, "content", origin + "/start", expected=b"ok")
        result = transfer(TransferEngine(timeout=3, retries=1), item)

    assert calls == ["/start", private] * 2
    if recover:
        assert (
            result.status is TransferStatus.COMPLETE
            and item.staging_path.read_bytes() == b"ok"
        )
        assert result.received_bytes == 2
    else:
        assert (
            result.status is TransferStatus.INTERRUPTED
            and not item.staging_path.exists()
        )
        (diagnostic,) = result.diagnostics
        assert (
            diagnostic.code is ErrorCode.TRANSFER_INTERRUPTED
            and diagnostic.retryable is True
        )
        assert "synthetic-runtime-token" not in str(diagnostic.to_dict())
        assert result.received_bytes == 0


@pytest.mark.parametrize("status", [401, 403, 404, 410])
def test_permanent_status_does_not_retry(tmp_path, status):
    calls = []

    def serve(handler):
        calls.append(handler.path)
        respond(handler, b"", status=status)

    with http_server(serve) as origin:
        item = request(tmp_path, "content", origin + "/missing", expected=b"ok")
        result = transfer(TransferEngine(timeout=3), item)
    assert calls == ["/missing"]
    assert result.status is TransferStatus.FAILED
    assert result.diagnostics[0].code is ErrorCode.SOURCE_UNAVAILABLE
    assert f"HTTP {status}" in result.diagnostics[0].message
    assert not item.staging_path.exists()


def test_restart_after_redirect_changes_representation_url(tmp_path):
    calls = []

    def serve(handler):
        calls.append((handler.path, handler.headers.get("Range")))
        if handler.path == "/start":
            handler.send_response(302)
            handler.send_header(
                "Location", "/first?sig=old" if len(calls) == 1 else "/second?sig=new"
            )
            handler.send_header("Content-Length", "0")
            handler.end_headers()
        elif handler.path == "/first?sig=old":
            respond(handler, b"wrong!", tag='"same-etag"', declared=14, cut=True)
        else:
            assert handler.path == "/second?sig=new"
            respond(handler, b"actual content", tag='"same-etag"')

    with http_server(serve) as origin:
        item = request(
            tmp_path, "content", origin + "/start", expected=b"actual content"
        )
        result = transfer(TransferEngine(timeout=3, retries=1), item)
    assert calls == [
        (path, None)
        for path in ("/start", "/first?sig=old", "/start", "/second?sig=new")
    ]
    assert result.status is TransferStatus.COMPLETE
    assert result.received_bytes == len(b"wrong!actual content")
    assert item.staging_path.read_bytes() == b"actual content"


def test_local_staging_write_error_does_not_retry_or_publish(tmp_path, monkeypatch):
    calls = []

    def serve(handler):
        calls.append(handler.path)
        respond(handler, b"body")

    from mona.storage.transfer import _Staging

    original = _Staging.open

    @contextmanager
    def failing_stream(self, expected):
        with original(self, expected) as (stream, measured, representation):

            class WriteError:
                def __getattr__(self, name):
                    return getattr(stream, name)

                def write(self, _data):
                    raise OSError("test disk full")

            yield WriteError(), measured, representation

    monkeypatch.setattr(_Staging, "open", failing_stream)
    with http_server(serve) as origin:
        item = request(tmp_path, "content", origin + "/content", expected=b"body")
        result = transfer(TransferEngine(timeout=3), item)
    assert calls == ["/content"]
    assert result.status is TransferStatus.FAILED
    assert result.diagnostics[0].code is ErrorCode.IO_ERROR
    assert not item.staging_path.exists()
    assert not list(tmp_path.glob("*.part"))


def test_parallel_retry_cools_same_host_without_stalling_another_host(
    tmp_path, monkeypatch
):
    class Clock:
        now = 1.0

        def monotonic(self):
            return self.now

    clock = Clock()
    monkeypatch.setattr("mona.transport.time", clock)
    paused_once, paused_twice, release = Event(), Event(), Event()
    threads = set()
    pause_lock = Lock()

    class ControlledRetry(RetryPolicy):
        def pause(self, delay):
            assert delay == 2
            with pause_lock:
                threads.add(get_ident())
                (paused_once if len(threads) == 1 else paused_twice).set()
            assert release.wait(5)

    calls = []

    def serve(handler):
        calls.append((handler.path, clock.now))
        if (
            handler.path == "/limited"
            and calls.count(("/limited", 1.0)) == 1
            and clock.now == 1
        ):
            handler.send_response(429)
            handler.send_header("Retry-After", "2")
            handler.send_header("Content-Length", "0")
            handler.end_headers()
        else:
            respond(handler, b"ok")

    retry = ControlledRetry()
    with http_server(serve) as origin, ThreadPoolExecutor(3) as workers:

        def submit(path, *, other_host=False):
            endpoint = (
                origin.replace("127.0.0.1", "localhost") if other_host else origin
            )
            item = request(tmp_path, path, endpoint + "/" + path, expected=b"ok")
            return workers.submit(
                transfer, TransferEngine(retry=retry, timeout=3, retries=1), item
            )

        initial = submit("limited")
        try:
            assert paused_once.wait(5)
            same = submit("same")
            assert paused_twice.wait(5)
            assert (
                submit("other", other_host=True).result(timeout=3).status
                is TransferStatus.COMPLETE
            )
            assert calls == [("/limited", 1.0), ("/other", 1.0)]
        finally:
            clock.now = 3.0
            release.set()
        assert all(
            future.result(timeout=3).status is TransferStatus.COMPLETE
            for future in (initial, same)
        )
    assert sorted(calls[2:]) == [("/limited", 3.0), ("/same", 3.0)]
