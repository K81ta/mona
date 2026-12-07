import gzip
from concurrent.futures import Future, ThreadPoolExecutor
from threading import Event

import httpx
import pytest

from mona import http
from mona.http import MetadataClient, RetryPolicy
from mona.models import DataError


def test_metadata_is_reused_only_within_one_invocation():
    calls = []

    def respond(request):
        calls.append((request.method, str(request.url)))
        return httpx.Response(200, json={"generation": len(calls)})

    url = "https://example.org/catalog"
    with MetadataClient(transport=httpx.MockTransport(respond)) as client:
        first = client.get(url, {"page": 2}).json()
        assert client.get(url, {"page": 2}).json() == first
        assert client.head(url).is_success
    with MetadataClient(transport=httpx.MockTransport(respond)) as client:
        assert client.get(url, {"page": 2}).json() != first
    assert len(calls) == 3


def test_concurrent_metadata_call_shares_inflight_request(monkeypatch):
    listing = "https://example.org/listing"
    started, joined, release = Event(), Event(), Event()
    calls = []

    class SharedFuture(Future):
        def result(self, *args, **kwargs):
            joined.set()
            return super().result(*args, **kwargs)

    def respond(request):
        url = str(request.url)
        calls.append(url)
        if url == listing:
            started.set()
            assert release.wait(5)
        return httpx.Response(200, json={"url": url})

    monkeypatch.setattr(http, "Future", SharedFuture)
    with MetadataClient(transport=httpx.MockTransport(respond)) as client, ThreadPoolExecutor(3) as workers:
        first = workers.submit(client.get, listing)
        try:
            assert started.wait(5)
            second = workers.submit(client.get, listing)
            assert joined.wait(5)
            other = workers.submit(client.get, "https://example.org/other")
            assert other.result(timeout=5).is_success
        finally:
            release.set()
        assert first.result(timeout=5).json() == second.result(timeout=5).json()
    assert calls == [listing, "https://example.org/other"]


def test_ncbi_key_scoped_to_https_api_and_removed_on_redirect(monkeypatch):
    key = "secret-for-test"
    monkeypatch.setenv("NCBI_API_KEY", key)
    calls = []

    def respond(request):
        calls.append((request.url.host, request.headers.get("api-key"), request.url.params.get("api_key")))
        if request.url.host == "api.ncbi.nlm.nih.gov":
            return httpx.Response(302, headers={"location": "https://other.org/data"})
        return httpx.Response(200, text="ok")

    with MetadataClient(transport=httpx.MockTransport(respond)) as client:
        assert str(client.get("https://api.ncbi.nlm.nih.gov/datasets/v2/genome").url) == "https://other.org/data"
        assert key not in str(client.get("https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi").url)
        client.head("https://ftp.ncbi.nlm.nih.gov/genomes")
        client.get("http://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi")
    assert calls == [
        ("api.ncbi.nlm.nih.gov", key, None), ("other.org", None, None),
        ("eutils.ncbi.nlm.nih.gov", None, key), ("ftp.ncbi.nlm.nih.gov", None, None),
        ("eutils.ncbi.nlm.nih.gov", None, None),
    ]


def test_decoded_metadata_and_missing_catalogue_replayed_in_memory():
    calls = []

    def respond(request):
        calls.append(request.url.path)
        if request.url.path == "/missing":
            return httpx.Response(404)
        return httpx.Response(200, content=gzip.compress(b"catalog"), headers={"Content-Encoding": "gzip"})

    with MetadataClient(transport=httpx.MockTransport(respond)) as client:
        for _ in range(2):
            assert client.get("https://example.org/list").content == b"catalog"
            with pytest.raises(httpx.HTTPStatusError) as exc:
                client.head("https://example.org/missing")
            assert exc.value.response.status_code == 404
    assert calls == ["/list", "/missing"]


def test_locator_can_renew_and_forbidden_retries():
    statuses = iter([403, 200, 200])
    calls = []

    def respond(request):
        calls.append(request.method)
        return httpx.Response(next(statuses), json={"url": f"https://files.example.org/member?token={len(calls)}"})

    url = "https://example.org/locator"
    with MetadataClient(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(httpx.HTTPStatusError):
            client.get_private(url)
        first = client.get_private(url).json()
        assert client.get_private(url).json() == first
        assert client.get_private(url, fresh=True).json() != first
    assert calls == ["GET"] * 3


@pytest.mark.parametrize("status", [200, 404])
@pytest.mark.parametrize("location", ["/releases/v3/?X-Amz-Signature=secret", "/sdlr/secret/"])
def test_catalogue_redirect_keeps_member_location_and_redacts_errors(status, location):
    url = "https://example.org/catalog"
    signed = "https://files.example.org" + location

    def respond(request):
        if str(request.url) == url:
            return httpx.Response(302, headers={"location": signed})
        return httpx.Response(status, text=signed)

    with MetadataClient(transport=httpx.MockTransport(respond)) as client:
        if status == 200:
            assert client.get(url).url.join("member.fna") == httpx.URL(signed).join("member.fna")
        else:
            with pytest.raises(httpx.HTTPStatusError) as caught:
                client.get(url)
            assert "secret" not in str(caught.value)


@pytest.mark.parametrize("url", ["https://example.org/source?token=secret", "https://files.example.org/sdlr/secret"])
def test_transport_error_redacts_temporary_credentials(url):
    def fail(request):
        raise httpx.ConnectError("connection failed", request=request)

    with MetadataClient(transport=httpx.MockTransport(fail)) as client:
        with pytest.raises(DataError, match="metadata request failed") as caught:
            client.head_private(url)
        assert "secret" not in str(caught.value)


def test_metadata_error_hides_credentialed_paths_and_unfollowed_locations():
    def respond(_):
        return httpx.Response(300, headers={"Location": "https://other.org/location-secret?sig=query-secret"})

    with MetadataClient(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(httpx.HTTPStatusError) as caught:
            client.get("https://user:password-secret@example.org/private-path-secret")
        assert "secret" not in str(caught.value)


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
