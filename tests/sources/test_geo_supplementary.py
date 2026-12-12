from pathlib import Path

import httpx
import pytest

from mona.contracts.common import ExecutionPolicy
from mona.contracts.diagnostics import ErrorCode, OperationError
from mona.contracts.sources import (
    Provider,
    ResolutionStatus,
    SearchQuery,
    UpstreamStatus,
)
from mona.core.intent import Intent, Request, dumps_intent, loads_intent
from mona.core.models import LogicalInput
from mona.core.pending import PendingResolution, validate_pending_context
from mona.core.snapshot import RequestResolution
from mona.sources.common import MetadataClient
from mona.sources.geo import GeoSupplementaryProvider

_FIXTURES = Path(__file__).parents[1] / "fixtures" / "sources" / "geo"
_SERIES = "/geo/series/GSE1nnn/GSE1000/suppl/"
_SAMPLE = "/geo/samples/GSMnnn/GSM37/suppl/"
_VIEWER = "/geo/query/acc.cgi"
_POLICY = ExecutionPolicy(allow_download=False)


@pytest.fixture
def geo():
    requests = []
    records = {"GSE1000": "series.soft", "GSM37": "sample.soft", "GSE9999": "absent.html"}
    directories = {_SERIES: "series-index.html", _SAMPLE: "sample-index.html"}
    headers = {
        _SERIES + "GSE1000_RAW.tar": (200, {"Content-Length": "32768", "ETag": '"archive-generation"'}),
        _SERIES + "counts.tsv.gz": (200, {"Content-Length": "3137"}),
        _SERIES + "filelist.txt": (200, {"Content-Length": "64"}),
        _SAMPLE + "reads + input.fastq.gz": (200, {"Content-Length": "2147483747"}),
    }

    def response(request):
        requests.append(request)
        if request.method == "HEAD":
            assert request.url.host == "ftp.ncbi.nlm.nih.gov"
            assert request.headers["Accept-Encoding"] == "identity"
            status, values = headers[request.url.path]
            return httpx.Response(status, headers=values)
        if request.url.path == _VIEWER:
            assert request.url.host == "www.ncbi.nlm.nih.gov"
            assert request.url.params["targ"] == "self"
            assert request.url.params["form"] == "text"
            assert request.url.params["view"] == "quick"
            return httpx.Response(200, text=(_FIXTURES / records[request.url.params["acc"]]).read_text())
        assert request.url.host == "ftp.ncbi.nlm.nih.gov"
        assert request.url.path.endswith("/suppl/")  # FILE GETs and SRA queries are forbidden in the fixture.
        filename = directories.get(request.url.path)
        return httpx.Response(404) if filename is None else httpx.Response(200, text=(_FIXTURES / filename).read_text())

    with MetadataClient(transport=httpx.MockTransport(response)) as client:
        yield GeoSupplementaryProvider(client), requests, directories, headers


@pytest.mark.parametrize(("accession", "title"), [
    ("gse1000", "Fixed supplementary archive example"), ("GSM37", "Fixed sample example"),
])
def test_fr28_accession_search_is_distinct_from_geo_linked_sra(geo, accession, title):
    provider, requests, _, _ = geo
    assert isinstance(provider, Provider)
    result = provider.search(SearchQuery(accession, distribution="supplementary"), policy=_POLICY)
    assert not result.diagnostics and result.next_cursor is None
    hit, = result.hits
    assert (hit.provider, hit.accession, hit.description) == ("geo_supplementary", accession.upper(), title)
    assert [request.url.path for request in requests] == [_VIEWER]


def test_fr28_lists_series_files_with_exact_head_lengths_and_preserves_archive(geo):
    provider, requests, _, _ = geo
    result = provider.resolve(Request("geo-series", provider.name, accession="GSE1000"), policy=_POLICY)
    assert result.status is ResolutionStatus.COMPLETE
    assert not result.diagnostics
    expected = {"GSE1000_RAW.tar": 32768, "counts.tsv.gz": 3137, "filelist.txt": 64}
    assert {item.source.member: item.evidence.size for item in result.distributions} == expected
    assert {item.source.distribution for item in result.distributions} == {"supplementary"}
    assert {item.source.accession for item in result.distributions} == {"GSE1000"}
    assert all(item.reads is None and item.source.url is None and not item.evidence.immutable_version
               for item in result.distributions)
    assert [request.method for request in requests] == ["GET", "HEAD", "HEAD", "HEAD"]
    archive = result.distributions[0].source
    location, = provider.locate(archive, policy=_POLICY, public_only=True)
    assert location.url == f"https://ftp.ncbi.nlm.nih.gov{_SERIES}GSE1000_RAW.tar"
    assert location.anonymous and location.representation_validator == '"archive-generation"'
    assert "archive-generation" not in repr(location)


def test_fr28_selected_sample_registers_in_a_pending_intent(geo):
    provider, requests, _, _ = geo
    member = "reads + input.fastq.gz"
    request = Request("sample-file", provider.name, accession="GSM37", distribution="supplementary", members=(member,),
                      output="imports/my_file.fastq.gz")
    intent = loads_intent(dumps_intent(Intent().with_request(request)))
    resolved = provider.resolve(intent.requests[0], policy=_POLICY)
    assert resolved.status is ResolutionStatus.COMPLETE
    distribution, = resolved.distributions
    assert distribution.source.member == member
    assert dict(distribution.source.metadata) == {"geo_sample": "GSM37"}
    assert distribution.suggested_path == request.output
    assert requests[-1].url.raw_path.decode("ascii") == _SAMPLE + "reads%20%2B%20input.fastq.gz"
    item = LogicalInput("input-file", distribution.suggested_path, (distribution.source,))
    pending = PendingResolution((item,), (RequestResolution(request.key, request.fingerprint, (item.id,)),), intent.fingerprint)
    validate_pending_context(pending, intent.with_pending(pending.pending_id, pending.record_id), None)


def test_geo_literal_and_pattern_selection_and_unavailable_files(geo):
    provider, requests, _, headers = geo
    selected = provider.resolve(Request("t", provider.name, accession="GSE1000", include=("*.gz",)), policy=_POLICY)
    assert [item.source.member for item in selected.distributions] == ["counts.tsv.gz"]
    assert [request.url.path for request in requests] == [_SERIES, _SERIES + "counts.tsv.gz"]
    headers[_SERIES + "counts.tsv.gz"] = (410, {})
    headers[_SERIES + "filelist.txt"] = (405, {})
    partial = provider.resolve(Request("t", provider.name, accession="GSE1000"), policy=_POLICY)
    assert partial.status is ResolutionStatus.PARTIAL
    assert [item.source.member for item in partial.distributions] == ["GSE1000_RAW.tar", "filelist.txt"]
    assert partial.distributions[-1].evidence.size is None
    assert {diagnostic.code for diagnostic in partial.diagnostics} == {ErrorCode.SOURCE_UNAVAILABLE, ErrorCode.UNKNOWN_SIZE}
    check, = provider.inspect((selected.distributions[0].source,), policy=_POLICY)
    assert check.status is UpstreamStatus.DISTRIBUTION_REMOVED
    with pytest.raises(OperationError) as failure:
        provider.locate(selected.distributions[0].source, policy=_POLICY)
    assert failure.value.diagnostic.code is ErrorCode.TARGET_NOT_FOUND


def test_geo_no_supplement_is_distinct_from_unknown_accession(geo):
    provider, _, directories, _ = geo
    del directories[_SERIES]
    empty = provider.resolve(Request("t", provider.name, accession="GSE1000"), policy=_POLICY)
    absent = provider.resolve(Request("t", provider.name, accession="GSE9999"), policy=_POLICY)
    assert empty.status is ResolutionStatus.UNAVAILABLE and empty.diagnostics[0].code is ErrorCode.SOURCE_UNAVAILABLE
    assert absent.status is ResolutionStatus.UNAVAILABLE and absent.diagnostics[0].code is ErrorCode.TARGET_NOT_FOUND
    assert provider.search(SearchQuery("GSE9999"), policy=_POLICY).diagnostics[0].code is ErrorCode.TARGET_NOT_FOUND


def test_geo_retains_verified_members_during_transient_file_errors(geo):
    provider, _, _, headers = geo
    headers[_SERIES + "counts.tsv.gz"] = (500, {})
    request = Request("series", provider.name, accession="GSE1000")
    partial = provider.resolve(request, policy=_POLICY)
    assert partial.status is ResolutionStatus.PARTIAL
    assert {item.source.member for item in partial.distributions} == {"GSE1000_RAW.tar", "filelist.txt"}
    assert partial.diagnostics[0].code is ErrorCode.SOURCE_UNAVAILABLE and partial.diagnostics[0].retryable
    headers[_SERIES + "filelist.txt"] = (410, {})
    headers[_SERIES + "GSE1000_RAW.tar"] = (410, {})
    unknown = provider.resolve(request, policy=_POLICY)
    assert unknown.status is ResolutionStatus.UNKNOWN and not unknown.distributions
    assert {diagnostic.retryable for diagnostic in unknown.diagnostics} == {None, True}


def test_geo_incompatible_selectors_and_offline_do_not_make_network_requests(geo):
    provider, requests, _, _ = geo
    invalid = provider.resolve(Request("series", provider.name, accession="GSE1000", distribution="ena_fastq"), policy=_POLICY)
    assert invalid.diagnostics[0].code is ErrorCode.INVALID_SELECTION
    offline = provider.search(SearchQuery("GSE1000"), policy=ExecutionPolicy(offline=True))
    assert offline.diagnostics[0].code is ErrorCode.OFFLINE
    assert not requests
