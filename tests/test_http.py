import gzip
import sqlite3
from contextlib import closing

import httpx
import pytest

from mona.http import MetadataClient
from mona.models import DataError


@pytest.fixture(autouse=True)
def cache(tmp_path, monkeypatch):
    monkeypatch.setenv("MONA_CACHE_DIR", str(tmp_path))


def no_network(request):
    pytest.fail(f"unexpected network access: {request.method} {request.url}")


def test_cache_survives_client_close_and_refresh_replaces_entry():
    url = "https://example.org/catalog"
    calls = []

    def respond(request):
        calls.append((request.method, str(request.url)))
        return httpx.Response(200, json={"generation": len(calls)})

    with MetadataClient(transport=httpx.MockTransport(respond)) as client:
        assert client.get(url, {"page": 2}).json()["generation"] == 1
        assert client.head(url).status_code == 200
    with MetadataClient(offline=True, transport=httpx.MockTransport(no_network)) as client:
        assert client.get(url, {"page": 2}).json()["generation"] == 1
        assert client.head(url).status_code == 200
        with pytest.raises(DataError, match="offline"):
            client.get(url, {"page": 3})
    with MetadataClient(refresh=True, transport=httpx.MockTransport(respond)) as client:
        assert client.get(url, {"page": 2}).json()["generation"] == 3
        assert client.get(url, {"page": 2}).json()["generation"] == 3
    with MetadataClient(transport=httpx.MockTransport(no_network)) as client:
        assert client.get(url, {"page": 2}).json()["generation"] == 3


def test_failed_cache_replacement_keeps_complete_previous_response(tmp_path):
    url = "https://example.org/catalog"

    def respond(version):
        def handler(request):
            if str(request.url) == url:
                return httpx.Response(302, headers={"location": f"{url}/{version}"})
            return httpx.Response(200, text=version, headers={"etag": version})
        return httpx.MockTransport(handler)

    with MetadataClient(transport=respond("first")) as client:
        client.get(url)
    with closing(sqlite3.connect(tmp_path / "metadata-v3.db")) as db:
        db.execute("""CREATE TRIGGER reject_write BEFORE INSERT ON responses
                      BEGIN SELECT RAISE(ABORT, 'simulated cache write failure'); END""")
    with MetadataClient(refresh=True, transport=respond("second")) as client:
        assert client.get(url).text == "second"
    with MetadataClient(offline=True, transport=httpx.MockTransport(no_network)) as client:
        cached = client.get(url)
        assert (str(cached.url), cached.headers["etag"], cached.text) == (f"{url}/first", "first", "first")


def test_ncbi_key_scoped_to_https_api_and_removed_on_redirect(tmp_path, monkeypatch):
    key = "secret-for-test"
    monkeypatch.setenv("NCBI_API_KEY", key)
    calls = []

    def respond(request):
        calls.append((request.url.host, request.headers.get("api-key"), request.url.params.get("api_key")))
        if request.url.host == "api.ncbi.nlm.nih.gov":
            return httpx.Response(302, headers={"location": "https://other.org/data"})
        return httpx.Response(200, text="ok")

    with MetadataClient(transport=httpx.MockTransport(respond)) as client:
        client.get("https://api.ncbi.nlm.nih.gov/datasets/v2/genome")
        client.get("https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi")
        client.head("https://ftp.ncbi.nlm.nih.gov/genomes")
        client.get("http://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi")
    with MetadataClient(offline=True, transport=httpx.MockTransport(no_network)) as client:
        response = client.get("https://api.ncbi.nlm.nih.gov/datasets/v2/genome")
        assert str(response.url) == "https://other.org/data"
    assert calls == [
        ("api.ncbi.nlm.nih.gov", key, None), ("other.org", None, None),
        ("eutils.ncbi.nlm.nih.gov", None, key), ("ftp.ncbi.nlm.nih.gov", None, None),
        ("eutils.ncbi.nlm.nih.gov", None, None),
    ]
    assert all(key.encode() not in file.read_bytes() for file in tmp_path.iterdir() if file.is_file())


def test_gzip_cached_and_missing_metadata_replayed():
    def respond(request):
        if request.url.path == "/missing":
            return httpx.Response(404)
        return httpx.Response(200, content=gzip.compress(b"catalog"), headers={"Content-Encoding": "gzip"})

    for transport, offline in [(respond, False), (no_network, True)]:
        with MetadataClient(offline=offline, transport=httpx.MockTransport(transport)) as client:
            assert client.get("https://example.org/list").content == b"catalog"
            with pytest.raises(httpx.HTTPStatusError) as exc:
                client.head("https://example.org/missing")
            assert exc.value.response.status_code == 404


@pytest.mark.parametrize(("status", "ttl"), [(200, 86400), (404, 300), (410, 300)])
def test_online_metadata_expires_and_offline_replays(status, ttl, monkeypatch):
    from mona import http

    now = 10**18
    monkeypatch.setattr(http, "time_ns", lambda: now)
    url = "https://example.org/release"
    calls = []

    def respond(request):
        calls.append(request.method)
        return httpx.Response(status if len(calls) == 1 else 200, text=str(len(calls)))

    def check(client):
        if status == 200:
            assert client.get(url).text == "1"
        else:
            with pytest.raises(httpx.HTTPStatusError) as exc:
                client.get(url)
            assert exc.value.response.status_code == status

    with MetadataClient(transport=httpx.MockTransport(respond)) as client:
        check(client)
        now += ttl * 10**9 - 1
        check(client)
        now += 1
        with MetadataClient(offline=True, transport=httpx.MockTransport(no_network)) as offline:
            check(offline)
        assert client.get(url).text == "2"
        assert calls == ["GET", "GET"]


def test_forbidden_refresh_invalidates_previous_response_and_is_rechecked():
    url = "https://example.org/data"
    statuses = iter([200, 403, 200])
    transport = httpx.MockTransport(lambda r: httpx.Response(next(statuses)))
    with MetadataClient(transport=transport) as client:
        client.get(url)
    with MetadataClient(refresh=True, transport=transport) as client:
        with pytest.raises(httpx.HTTPStatusError):
            client.get(url)
    with MetadataClient(offline=True, transport=httpx.MockTransport(no_network)) as client:
        with pytest.raises(DataError, match="offline metadata cache miss"):
            client.get(url)
    with MetadataClient(transport=transport) as client:
        assert client.get(url).status_code == 200


def test_private_catalogue_reuses_selection_within_invocation_but_renews_location(tmp_path):
    calls = []
    url = "https://example.org/locator"

    def respond(request):
        calls.append(request.method)
        return httpx.Response(200, json={"url": f"https://files.example.org/member?token=private-{len(calls)}"})

    with MetadataClient(transport=httpx.MockTransport(respond)) as client:
        first = client.get_private(url, {"acc": "SRR1"}).json()
        assert client.get_private(url, {"acc": "SRR1"}).json() == first
        assert client.get_private(url, {"acc": "SRR1"}, fresh=True).json() != first
    assert calls == ["GET", "GET"]
    assert all(b"token=private" not in file.read_bytes() for file in tmp_path.iterdir() if file.is_file())
    with MetadataClient(offline=True, transport=httpx.MockTransport(no_network)) as client:
        with pytest.raises(DataError, match="offline metadata cache miss"):
            client.get_private(url, {"acc": "SRR1"})


def test_private_error_omits_signed_query_and_redirect(tmp_path):
    def respond(request):
        if request.url.host == "example.org":
            return httpx.Response(302, headers={"location": "https://other.org/file?token=redirect-secret"})
        return httpx.Response(403)

    with MetadataClient(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(httpx.HTTPStatusError) as caught:
            client.head_private("https://example.org/source?token=original-secret")
    assert "403" in str(caught.value)
    assert "secret" not in str(caught.value)
    assert all(b"secret" not in file.read_bytes() for file in tmp_path.iterdir() if file.is_file())


def test_private_head_errors_omit_temporary_archive_path():
    signed = "https://files.example.org/sdlr/secret-path-token"
    with MetadataClient(transport=httpx.MockTransport(lambda r: httpx.Response(503))) as client:
        with pytest.raises(httpx.HTTPStatusError, match="503") as caught:
            client.head_private(signed)
        assert "secret-path-token" not in str(caught.value)
    with MetadataClient(offline=True, transport=httpx.MockTransport(no_network)) as client:
        with pytest.raises(DataError, match="offline metadata cache miss") as caught:
            client.head(signed)
        assert "secret-path-token" not in str(caught.value)


@pytest.mark.parametrize("status", [200, 404])
@pytest.mark.parametrize("location", ["/releases/v3/?X-Amz-Signature=secret", "/sdlr/secret/"])
def test_public_catalogue_redirect_to_signed_location_stays_private(tmp_path, status, location):
    url = "https://example.org/catalog"
    signed = "https://files.example.org" + location
    calls = []

    def respond(request):
        calls.append(str(request.url))
        if str(request.url) == url:
            return httpx.Response(302, headers={"location": signed})
        return httpx.Response(status, text=signed)

    with MetadataClient(transport=httpx.MockTransport(respond)) as client:
        for _ in range(2):
            if status == 200:
                response = client.get(url)
                assert response.text == signed
                assert response.url.join("member.fna") == httpx.URL(signed).join("member.fna")
            else:
                with pytest.raises(httpx.HTTPStatusError) as caught:
                    client.get(url)
                assert "secret" not in str(caught.value)
    assert calls == [url, signed]
    with MetadataClient(offline=True, transport=httpx.MockTransport(no_network)) as client:
        with pytest.raises(DataError, match="offline metadata cache miss"):
            client.get(url)
    assert all(b"secret" not in file.read_bytes() for file in tmp_path.iterdir() if file.is_file())
