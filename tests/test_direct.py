import base64
import hashlib

import httpx
import pytest

from mona.http import MetadataClient
from mona.models import DataError
from mona.providers.direct import resolve_url


SPEC = {"url": "https://example.org/data.gz"}


def binary_digest(algorithm, content):
    return base64.b64encode(hashlib.new(algorithm, content).digest()).decode()


@pytest.fixture
def resolve(tmp_path, monkeypatch):
    monkeypatch.setenv("MONA_CACHE_DIR", str(tmp_path / "cache"))

    def request(status, headers=None):
        calls = []

        def handler(request):
            calls.append(request.method)
            assert request.headers["Accept-Encoding"] == "identity"
            return httpx.Response(status, headers=headers)

        with MetadataClient(transport=httpx.MockTransport(handler)) as client:
            result = resolve_url(client, "dataset", SPEC)
        assert calls == ["HEAD"]
        return result["files"][0]

    return request


def test_published_representation_digest_and_exact_size(resolve):
    body = b"distribution content"
    assert resolve(200, {
        "content-length": str(len(body)),
        "repr-digest": f"sha-256=:{binary_digest('sha256', body)}:",
        "content-digest": f"sha-256=:{binary_digest('sha256', b'')}:",
        "etag": "\"" + hashlib.md5(b"arbitrary etag").hexdigest() + "\"",
    }) == {"size_bytes": len(body), "checksum": "sha256:" + hashlib.sha256(body).hexdigest()}


def test_published_legacy_representation_md5_and_zero_size(resolve):
    assert resolve(200, {
        "content-length": "0",
        "content-md5": binary_digest("md5", b""),
    }) == {"size_bytes": 0, "checksum": "md5:" + hashlib.md5(b"").hexdigest()}


def test_head_content_digest_or_etag_alone_does_not_pin(resolve):
    assert resolve(200, {
        "content-length": "32",
        "content-digest": f"sha-256=:{binary_digest('sha256', b'')}:",
        "etag": "\"" + hashlib.md5(b"other").hexdigest() + "\"",
    }) == {"size_bytes": 32}


@pytest.mark.parametrize("status", [403, 405, 501])
def test_unsupported_head_leaves_all_metadata_unknown(resolve, status):
    assert resolve(status, {"content-length": "16"}) == {}


def test_content_encoding_or_partial_content_is_not_metadata_for_the_selected_bytes(resolve):
    assert resolve(200, {"content-encoding": "gzip", "content-length": "30"}) == {}
    assert resolve(206, {"content-range": "bytes 0-8/36", "content-length": "9"}) == {}


def test_failed_metadata_server_is_an_error(resolve):
    with pytest.raises(DataError, match="dataset.*HTTP 503"):
        resolve(503)


def test_ftp_works_with_no_metadata_client():
    assert resolve_url(None, "ftp", {"url": "ftp://example.org/bio.gz"}) == {"files": [{}]}


def test_disagreeing_valid_digests_are_a_metadata_error(resolve):
    with pytest.raises(DataError, match="conflicting"):
        resolve(200, {
            "digest": f"sha-256={binary_digest('sha256', b'one')}",
            "x-checksum-sha256": hashlib.sha256(b"two").hexdigest(),
        })
