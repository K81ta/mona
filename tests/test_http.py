import gzip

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
    with MetadataClient(transport=httpx.MockTransport(no_network)) as client:
        assert client.get(url, {"page": 2}).json()["generation"] == 3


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
