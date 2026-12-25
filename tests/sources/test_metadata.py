"""Regressions for the shared HTTP boundary and retry policy."""

import gzip
import socket
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import httpx
import pytest

from mona import transport
from mona.contracts.diagnostics import ErrorCode, OperationError
from mona.core.errors import DataError
from mona.sources.metadata import MetadataClient
from mona.transport import RetryPolicy


def test_cancellation_releases_a_long_retry_after_wait(monkeypatch):
    retry = RetryPolicy()
    waiting = Event()
    pause = retry.pause

    def paused(delay):
        waiting.set()
        return pause(delay)

    monkeypatch.setattr(retry, "pause", paused)
    with ThreadPoolExecutor(1) as worker:
        response = httpx.Response(429, request=httpx.Request("GET", "https://example.org/catalog"),
                                  headers={"Retry-After": "99999999999999999999"})
        retry.delay(0, response)
        future = worker.submit(retry.wait, "example.org")
        try:
            assert waiting.wait(5)
        finally:
            retry.cancel()
        with pytest.raises(DataError, match="retry interrupted"):
            future.result(timeout=5)


def test_anonymous_archive_redirects_never_forward_environment_auth_or_cookies(monkeypatch):
    monkeypatch.setenv("NCBI_API_KEY", "a-private-key")
    monkeypatch.setenv("HTTPS_PROXY", "https://user:secret@proxy.example.org")
    calls = []

    def respond(request):
        calls.append(request)
        if request.url.path == "/archive":
            return httpx.Response(302, headers={"Location": "/metadata", "Set-Cookie": "session=private"})
        return httpx.Response(200, content=gzip.compress(b"catalogue"), headers={"Content-Encoding": "gzip"})

    with MetadataClient(transport=httpx.MockTransport(respond), public_only=True) as client:
        assert client.get("https://api.ncbi.nlm.nih.gov/archive").text == "catalogue"
        assert client.get("https://api.ncbi.nlm.nih.gov/archive").text == "catalogue"
    assert len(calls) == 4
    assert all("cookie" not in request.headers and "api-key" not in request.headers
               and "authorization" not in request.headers and "api_key" not in request.url.params for request in calls)


def test_public_metadata_rejects_a_credentialed_redirect_before_contact():
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(302, headers={"Location": "https://example.org/other?token=private"})

    with MetadataClient(transport=httpx.MockTransport(respond), public_only=True) as client, pytest.raises(OperationError) as exc:
        client.get("https://example.org/metadata")
    assert exc.value.diagnostic.code is ErrorCode.PRIVACY_RESTRICTION
    assert "private" not in str(exc.value)
    assert len(calls) == 1


@pytest.mark.parametrize(("header", "expected"), [
    ("Thu, 01 Jan 1970 00:00:09 GMT", 9.0),
    ("Wed, 31 Dec 1969 23:59:59 GMT", 0.25),
    ("NaN", 0.25), ("Infinity", 0.25), ("9" * 310, 0.25),
])
def test_retry_after_http_date_and_malformed_values(monkeypatch, header, expected):
    monkeypatch.setattr(transport.time, "time", lambda: 0.0)
    response = httpx.Response(429, request=httpx.Request("GET", "https://example.org/"), headers={"Retry-After": header})
    assert RetryPolicy().delay(0, response) == expected



def test_real_metadata_transport_checks_resolved_public_address_before_connecting(monkeypatch):
    def resolve(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", 443))]

    def forbidden(*args, **kwargs):
        pytest.fail("Metadata opened a connection to a disallowed address")

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    with MetadataClient(public_only=True) as client, pytest.raises(OperationError) as exc:
        client.get("https://archive.example.org/metadata")
    assert exc.value.diagnostic.code is ErrorCode.PRIVACY_RESTRICTION
