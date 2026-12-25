import base64
import ftplib
import hashlib
import json
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import httpx
import pytest

from mona.contracts.common import ExecutionPolicy
from mona.contracts.diagnostics import ErrorCode, OperationError
from mona.contracts.sources import (
    EvidenceBasis,
    Provider,
    ResolutionStatus,
    SearchQuery,
    UpstreamStatus,
)
from mona.core.intent import Intent, Request
from mona.core.models import LogicalInput, Source
from mona.core.pending import PendingResolution, validate_pending_context
from mona.core.snapshot import RequestResolution
from mona.sources.common import MetadataClient
from mona.sources.external import LocalProvider, UrlProvider, ZenodoProvider

_FIXTURES = Path(__file__).parents[1] / "fixtures" / "sources" / "external"
_RECORDS = "/api/records"
_FILE = "table/measurements.tsv"
_MD5 = "5d41402abc4b2a76b9719d911017c592"
_POLICY = ExecutionPolicy(allow_download=False)


@pytest.fixture
def zenodo():
    paths = []
    routes = {
        f"{_RECORDS}/123": (302, f"https://zenodo.org{_RECORDS}/124"),
        f"{_RECORDS}/124": (200, json.loads((_FIXTURES / "zenodo-record.json").read_text())),
        f"{_RECORDS}/124/files": (200, json.loads((_FIXTURES / "zenodo-files.json").read_text())),
    }

    def respond(request):
        assert request.method == "GET" and request.url.host == "zenodo.org"
        assert "Authorization" not in request.headers and "Cookie" not in request.headers
        paths.append(request.url.path)
        status, payload = routes[request.url.path]
        if status in {301, 302, 307, 308}:
            return httpx.Response(status, headers={"Location": payload})
        return httpx.Response(status, json=payload)

    with MetadataClient(transport=httpx.MockTransport(respond)) as client:
        yield ZenodoProvider(client), routes, paths


@pytest.mark.parametrize("selector", ["123", "doi:10.5281/zenodo.123", "https://zenodo.org/record/123"])
def test_fr27_zenodo_versioned_search_and_intent_evidence(zenodo, selector):
    provider, _, paths = zenodo
    assert isinstance(provider, Provider)
    hit, = provider.search(SearchQuery(selector), policy=_POLICY).hits
    assert (hit.provider, hit.accession, hit.description) == ("zenodo", "124", "Fixed Zenodo record")
    request = Request("file", "zenodo", accession=selector, distribution="files", release="2.0.1", members=(_FILE,),
                      expected_checksums={"md5": _MD5})
    result = provider.resolve(request, policy=_POLICY)
    assert result.status is ResolutionStatus.COMPLETE and not result.diagnostics
    item, = result.distributions
    assert (item.source.accession, item.source.member, item.source.metadata["concept_accession"]) == ("124", _FILE, selector)
    assert item.source.metadata["version"] == "2.0.1"
    assert item.source.metadata["release"] == "124"
    assert item.source.url is None and item.source.checksums == {"md5": _MD5}
    assert item.evidence.size == 5 and item.evidence.immutable_version and item.evidence.current_version_confirmed
    assert {(digest.checksum, digest.basis) for digest in item.evidence.checksums} == {
        (_MD5, EvidenceBasis.CURRENT_UPSTREAM), (_MD5, EvidenceBasis.USER_EXPECTATION),
    }
    intent = Intent((request,))
    logical = LogicalInput("zenodo-file", item.suggested_path, (item.source,))
    pending = PendingResolution((logical,), (RequestResolution(request.key, request.fingerprint, (logical.id,)),), intent.fingerprint)
    validate_pending_context(pending, intent.with_pending(pending.pending_id, pending.record_id), None)
    assert paths == [f"{_RECORDS}/123", f"{_RECORDS}/124", f"{_RECORDS}/123", f"{_RECORDS}/124", f"{_RECORDS}/124/files"]


def test_zenodo_pinned_member_has_fresh_ephemeral_location_and_no_concept_lookup(zenodo):
    provider, routes, paths = zenodo
    request = Request("file", "zenodo", accession="123", release="124", members=(_FILE,))
    source = provider.resolve(request, policy=_POLICY).distributions[0].source
    assert paths == [f"{_RECORDS}/124", f"{_RECORDS}/124/files"]
    record_files = routes[f"{_RECORDS}/124/files"][1]["entries"]
    record_files[0]["links"]["content"] = "https://archive.example/reissued?signature=new-fixture-secret"
    location, = provider.locate(source, public_only=True, policy=_POLICY)
    assert location.url.endswith("?signature=new-fixture-secret") and location.anonymous
    assert "secret" not in repr(location) and "secret" not in json.dumps(source.to_dict())
    assert provider.inspect((source,), policy=_POLICY)[0].status is UpstreamStatus.AVAILABLE
    record_files[0]["checksum"] = "md5:" + "0" * 32
    assert provider.inspect((source,), policy=_POLICY)[0].status is UpstreamStatus.CHECKSUM_CHANGED
    assert all(path.startswith(f"{_RECORDS}/124") for path in paths)


def test_zenodo_partial_and_restricted_files_remain_unavailable(zenodo):
    provider, routes, _ = zenodo
    routes[f"{_RECORDS}/124/files"][1]["entries"][0]["access"]["hidden"] = True
    partial = provider.resolve(Request("all", "zenodo", accession="124"), policy=_POLICY)
    assert partial.status is ResolutionStatus.PARTIAL
    assert [item.source.member for item in partial.distributions] == ["record.tar.gz"]
    assert partial.diagnostics[0].code is ErrorCode.PRIVACY_RESTRICTION
    explicit = provider.resolve(Request("one", "zenodo", accession="124", members=("record.tar.gz",)), policy=_POLICY)
    assert explicit.status is ResolutionStatus.COMPLETE and explicit.distributions[0].evidence.size == 1025
    routes[f"{_RECORDS}/124"][1]["access"]["files"] = "restricted"
    restricted = provider.resolve(Request("all", "zenodo", accession="124"), policy=_POLICY)
    assert restricted.status is ResolutionStatus.UNAVAILABLE and not restricted.distributions
    with pytest.raises(OperationError) as error:
        provider.locate(explicit.distributions[0].source, policy=_POLICY, public_only=True)
    assert error.value.diagnostic.code is ErrorCode.PRIVACY_RESTRICTION


def test_zenodo_rejects_moved_pinned_record_and_malformed_locator(zenodo):
    provider, routes, _ = zenodo
    request = Request("file", "zenodo", accession="124", members=(_FILE,))
    source = provider.resolve(request, policy=_POLICY).distributions[0].source
    entry = routes[f"{_RECORDS}/124/files"][1]["entries"][0]
    entry["links"]["content"] = "https://127.0.0.1/data?secret=fixture-secret"
    unverified = provider.resolve(request, policy=_POLICY)
    assert unverified.status is ResolutionStatus.UNKNOWN and not unverified.distributions
    assert unverified.diagnostics[0].code is ErrorCode.SOURCE_UNVERIFIED and "fixture-secret" not in repr(unverified)
    routes[f"{_RECORDS}/124"][1]["id"] = 125
    inspected, = provider.inspect((source,), policy=_POLICY)
    assert inspected.status is UpstreamStatus.UNKNOWN and inspected.diagnostics[0].code is ErrorCode.SOURCE_CHANGED
    with pytest.raises(OperationError) as error:
        provider.locate(source, policy=_POLICY, public_only=True)
    assert error.value.diagnostic.code is ErrorCode.SOURCE_CHANGED


def test_zenodo_does_not_accept_an_unrelated_record_returned_for_an_alias(zenodo):
    provider, routes, paths = zenodo
    routes[f"{_RECORDS}/124"][1]["conceptrecid"] = "127"
    request = Request("file", "zenodo", accession="123", members=(_FILE,))
    result = provider.resolve(request, policy=_POLICY)
    assert result.status is ResolutionStatus.UNKNOWN and not result.distributions
    assert result.diagnostics[0].code is ErrorCode.SOURCE_UNVERIFIED
    assert paths == [f"{_RECORDS}/123", f"{_RECORDS}/124"]


def test_zenodo_reports_unknown_size_for_a_catalogued_file(zenodo):
    provider, routes, _ = zenodo
    del routes[f"{_RECORDS}/124/files"][1]["entries"][0]["size"]
    result = provider.resolve(Request("file", "zenodo", accession="124", members=(_FILE,)), policy=_POLICY)
    assert result.status is ResolutionStatus.COMPLETE
    item, = result.distributions
    assert item.evidence.size is None and item.source.checksums == {"md5": _MD5}
    assert result.diagnostics[0].code is ErrorCode.UNKNOWN_SIZE


class _LoopbackTransport(httpx.BaseTransport):
    """Send public fixture coordinates only to the isolated HTTP test server."""

    def __init__(self, port):
        self.port = port
        self.transport = httpx.HTTPTransport(trust_env=False)

    def handle_request(self, request):
        assert request.url.host == "direct.example"
        target = request.url.copy_with(scheme="http", host="127.0.0.1", port=self.port)
        return self.transport.handle_request(httpx.Request(request.method, target, headers=request.headers, stream=request.stream))

    def close(self):
        self.transport.close()


@contextmanager
def _direct_server():
    records = []
    state = {"body": b"the first representation", "status": 200, "digest": True}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_HEAD(self):
            records.append((self.command, self.path, self.headers.get("Accept-Encoding")))
            self.send_response(state["status"])
            if state["status"] == 200:
                self.send_header("Content-Length", str(len(state["body"])))
                self.send_header("ETag", '"5d41402abc4b2a76b9719d911017c592"')
                if state["digest"]:
                    digest = base64.b64encode(hashlib.sha256(state["body"]).digest()).decode("ascii")
                    self.send_header("Repr-Digest", f"sha-256=:{digest}:")
                empty_hash = base64.b64encode(hashlib.sha512(b"").digest()).decode("ascii")
                self.send_header("Content-Digest", f"sha-512=:{empty_hash}:")
            self.end_headers()

        def do_GET(self):
            records.append((self.command, self.path, self.headers.get("Accept-Encoding")))
            self.send_error(500, "Body download outside the transfer port")

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_port, state, records
        finally:
            server.shutdown()
            thread.join()


def test_direct_url_fresh_metadata_never_reads_body_and_changes_remain_visible():
    url = "https://direct.example/release/data.tar.gz"
    with _direct_server() as (port, state, records), MetadataClient(transport=_LoopbackTransport(port)) as client:
        provider = UrlProvider(client)
        request = Request("direct", "url", url=url)
        distribution, = provider.resolve(request, policy=_POLICY).distributions
        assert distribution.source.url == url and distribution.suggested_path == "data.tar.gz"
        assert distribution.evidence.size == len(state["body"])
        assert distribution.source.checksums == {"sha256": hashlib.sha256(state["body"]).hexdigest()}
        assert not distribution.evidence.immutable_version and not distribution.evidence.current_version_confirmed
        location, = provider.locate(distribution.source, public_only=True, policy=_POLICY)
        assert location.url == url and location.anonymous
        state["body"] = b"changed"
        observed, = provider.inspect((distribution.source,), policy=_POLICY)
        assert observed.status is UpstreamStatus.CHECKSUM_CHANGED and observed.current.evidence.size == 7
        state["digest"] = False
        fresh, = provider.resolve(request, policy=_POLICY).distributions
        assert not fresh.evidence.checksums and not fresh.source.checksums
        state["status"] = 405
        unknown_size = provider.resolve(request, policy=_POLICY)
        assert unknown_size.status is ResolutionStatus.COMPLETE
        assert unknown_size.diagnostics[0].code is ErrorCode.UNKNOWN_SIZE
        assert unknown_size.distributions[0].evidence.size is None
        assert provider.inspect((distribution.source,), policy=_POLICY)[0].status is UpstreamStatus.UNKNOWN
        state["status"] = 410
        assert provider.inspect((distribution.source,), policy=_POLICY)[0].status is UpstreamStatus.DISTRIBUTION_REMOVED
        assert records == [("HEAD", "/release/data.tar.gz", "identity")] * 6


def test_direct_url_does_not_follow_metadata_redirect_to_private_http():
    requests = []

    def reply(request):
        requests.append(request)
        return httpx.Response(302, headers={"Location": "http://127.0.0.1/file?secret=fixture-secret"})

    with MetadataClient(transport=httpx.MockTransport(reply)) as client:
        provider = UrlProvider(client)
        result = provider.resolve(Request("direct", "url", url="https://direct.example/data"), policy=_POLICY)
    assert result.status is ResolutionStatus.UNAVAILABLE and not result.distributions
    assert len(requests) == 1 and result.diagnostics[0].code is ErrorCode.PRIVACY_RESTRICTION
    assert "fixture-secret" not in repr(result)


@pytest.mark.parametrize("misleading_header", [
    {"Content-Range": "bytes 0-31/64"}, {"Content-Encoding": "gzip"},
])
def test_direct_url_ignores_non_identity_or_ranged_metadata(misleading_header):
    digest = base64.b64encode(hashlib.sha256(b"body").digest()).decode("ascii")
    headers = {"Content-Length": "4", "Repr-Digest": f"sha-256=:{digest}:"} | misleading_header
    with MetadataClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, headers=headers))) as client:
        request = Request("download", "url", url="https://direct.example/downloads/")
        result = UrlProvider(client).resolve(request, policy=_POLICY)
    item, = result.distributions
    assert item.suggested_path == "download"
    assert item.evidence.size is None and not item.source.checksums


def test_ftp_metadata_uses_anonymous_size_without_retrieving_bytes(monkeypatch):
    events = []

    class FakeFTP:
        def __init__(self, *, timeout):
            assert timeout > 0

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def connect(self, host, port):
            events.append((host, port))

        def login(self):
            events.append("anonymous")

        def voidcmd(self, command):
            events.append(command)

        def size(self, path):
            events.append(path)
            return 32000

    monkeypatch.setattr(ftplib, "FTP", FakeFTP)
    url = "ftp://direct.example/files/pack%20data.gz"
    with MetadataClient() as client:
        provider = UrlProvider(client)
        distribution, = provider.resolve(Request("file", "url", url=url), policy=_POLICY).distributions
        assert distribution.evidence.size == 32000 and distribution.suggested_path == "pack data.gz"
        assert provider.locate(distribution.source, policy=_POLICY, public_only=True)[0].url == url
        assert provider.resolve(Request("file", "url", url=url), policy=ExecutionPolicy(offline=True)).diagnostics[0].code is ErrorCode.OFFLINE
    assert events == [("direct.example", 21), "anonymous", "TYPE I", "/files/pack data.gz"]


def test_local_is_a_portable_declaration_and_has_no_public_locator():
    def reject_network(_):
        pytest.fail("Local declarations must not use HTTP")

    with MetadataClient(transport=httpx.MockTransport(reject_network)) as client:
        provider = LocalProvider(client)
        policy = ExecutionPolicy(offline=True)
        request = Request("local-file", "local", path="saved/input.tar.gz", expected_checksums={"md5": _MD5})
        distribution, = provider.resolve(request, policy=policy).distributions
        assert isinstance(provider, Provider)
        assert distribution.source == Source("local") and distribution.suggested_path == "saved/input.tar.gz"
        assert distribution.evidence.checksums[0].basis is EvidenceBasis.USER_EXPECTATION
        observation, = provider.inspect((distribution.source,), policy=policy)
        assert observation.status is UpstreamStatus.UNKNOWN and observation.diagnostics[0].code is ErrorCode.LOCAL_CONTENT_REQUIRED
        with pytest.raises(OperationError) as error:
            provider.locate(distribution.source, policy=policy, public_only=True)
        assert error.value.diagnostic.code is ErrorCode.LOCAL_CONTENT_REQUIRED
        reserved = provider.resolve(Request("metadata", "local", path="mona.toml"), policy=policy)
        assert reserved.diagnostics[0].code is ErrorCode.INVALID_PATH and not reserved.distributions
