import hashlib
import json
from dataclasses import dataclass, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import httpx
import pytest

from mona.contracts.common import ExecutionPolicy, ProjectFiles
from mona.contracts.diagnostics import ErrorCode, OperationError
from mona.contracts.sources import (
    AdoptionDisposition,
    AdoptionEngine,
    AdoptionInput,
    AdoptionRelation,
    ChecksumEvidence,
    Distribution,
    DistributionEvidence,
    DistributionSet,
    EvidenceBasis,
    Provider,
    ReadRelation,
    ResolutionStatus,
    SearchQuery,
    TransportLocation,
    UpstreamStatus,
)
from mona.contracts.sources import ProviderRegistry as RegistryPort
from mona.core.canonical import ValidationError
from mona.core.intent import Intent, Request, write_intent
from mona.core.models import (
    Content,
    LogicalInput,
    LogicalInputOrigin,
    Source,
    initial_logical_input_ids,
)
from mona.core.pending import PendingResolution
from mona.core.snapshot import RequestResolution
from mona.resolution.pending import PendingController, load_project
from mona.sources import (
    BaseProvider,
    MetadataClient,
    ProviderRegistry,
    default_registry,
    resolve_request,
)
from mona.sources.adoption import GenericAdoptionEngine
from mona.sources.common import concrete_coordinates
from mona.storage.journal import ProjectJournal

_CATALOGUE = Path(__file__).parents[1] / "fixtures" / "sources" / "provider_common" / "catalogue.json"
_POLICY = ExecutionPolicy()
_ORIGIN = "https://catalogue.example.org"


class _ProbeProvider(BaseProvider):
    name = "geo"

    def __init__(self, client, records):
        super().__init__(client)
        self.records = records
        self.positions = ()

    def _resolve(self, request, *, policy):
        records = self.records
        if request.distribution is not None:
            records = tuple(item for item in records if item.source.distribution == request.distribution)
        return DistributionSet(request.key, ResolutionStatus.COMPLETE, records)

    def _inspect(self, source, *, policy):
        return next((item for item in self.records if concrete_coordinates(item.source) == concrete_coordinates(source)), None)

    def _locations(self, source, *, policy, public_only):
        return self.positions


@pytest.fixture
def records():
    distributions = []
    for row in json.loads(_CATALOGUE.read_text()):
        run, distribution, member = row["run"], row["distribution"], row["member"]
        metadata = {"geo_series": "GSE91", "run": run, "archive_sample": row["sample"], "biosample": row["biosample"]}
        checksums = row["checksums"]
        source = Source("geo", run, distribution, member, f"{_ORIGIN}/{run}/{distribution}/{member}", metadata, checksums)
        evidence = DistributionEvidence(
            size=row["size"], checksums=tuple(
                ChecksumEvidence(name, digest, EvidenceBasis.CURRENT_UPSTREAM) for name, digest in checksums.items()
            ),
        )
        distributions.append(Distribution(source, evidence, suggested_path=f"{run}/{member}"))
    return tuple(distributions)


@pytest.fixture
def provider(records):
    def network_disabled(request):
        pytest.fail("This test must not perform network I/O.")

    with MetadataClient(transport=httpx.MockTransport(network_disabled)) as metadata:
        yield _ProbeProvider(metadata, records)


def test_custom_registry_satisfies_port_and_keeps_unknown_source_portable(provider):
    registry = ProviderRegistry((provider,), aliases={"geo-reads": "geo"})
    assert isinstance(registry, RegistryPort)
    assert isinstance(registry.get("geo-reads"), Provider)
    assert registry.get("geo-reads") is registry.get("geo") is provider
    assert registry.names() == ("geo", "geo-reads")
    unknown = Source("unknown", "acc", "version", "member")
    with pytest.raises(OperationError) as error:
        registry.get(unknown.provider)
    assert error.value.diagnostic.code is ErrorCode.UNSUPPORTED_PROVIDER
    assert Source.from_dict(unknown.to_dict()) == unknown
    with pytest.raises(ValidationError, match="duplicate"):
        ProviderRegistry((provider, provider))


def test_default_registry_installs_builtin_providers_and_aliases():
    with default_registry() as registry:
        expected = {
            "ena", "ncbi", "reads", "geo", "geo_supplementary", "ncbi_refseq", "ncbi_genbank", "ensembl",
            "gencode", "zenodo", "url", "local",
        }
        assert all(registry.get(name).name == name for name in expected)
        assert registry.get("geo_reads") is registry.get("geo")
        assert registry.get("geo_supplementary_files") is registry.get("geo_supplementary")
        assert registry.get("sra") is registry.get("ncbi_reads") is registry.get("ncbi")
        assert registry.get("geo") is not registry.get("geo_supplementary")


def test_offline_provider_ports_allow_local_intent_without_archive_io(provider):
    policy = ExecutionPolicy(offline=True)
    request = Request("study", "geo", accession="GSE91")
    source = provider.records[0].source
    result = provider.resolve(request, policy=policy)
    assert result.status is ResolutionStatus.UNKNOWN
    assert result.diagnostics[0].code is ErrorCode.OFFLINE
    assert provider.search(SearchQuery("GSE91"), policy=policy).diagnostics[0].code is ErrorCode.OFFLINE
    observation, = provider.inspect((source,), policy=policy)
    assert observation.source == source
    assert observation.diagnostics[0].code is ErrorCode.OFFLINE
    with pytest.raises(OperationError) as error:
        provider.locate(source, policy=policy)
    assert error.value.diagnostic.code is ErrorCode.OFFLINE

    with default_registry(client=provider.client) as registry:
        local = registry.resolve(Request("manual", "local", path="local/data.txt"), policy=policy)
        member, = local.distributions
        assert member.suggested_path == "local/data.txt"
        assert member.source == Source("local")


def test_same_run_formats_and_submitted_basenames_keep_exact_coordinates(provider):
    request = Request(
        "study", "geo-reads", accession="GSE91", distribution="submitted",
        members=("arbitrary.fastq.gz",), placement="data",
    )
    registry = ProviderRegistry((provider,), aliases={"geo-reads": "geo"})
    result = resolve_request(request, registry=registry, policy=_POLICY)
    assert result.status is ResolutionStatus.COMPLETE
    first, second = result.distributions
    assert first.source.member == second.source.member
    assert first.suggested_path == "data/ERR101/arbitrary.fastq.gz"
    assert second.suggested_path == "data/ERR102/arbitrary.fastq.gz"
    assert first.source.accession != second.source.accession

    archived, = provider.resolve(
        replace(request, provider="geo", distribution="ena_fastq"), policy=_POLICY,
    ).distributions
    assert first.source.accession == archived.source.accession
    assert first.source.member == archived.source.member
    assert first.source.checksums != archived.source.checksums
    assert first.evidence.size != archived.evidence.size
    assert len(set(initial_logical_input_ids(
        LogicalInputOrigin(request.key, item.source, item.suggested_path)
        for item in (first, second, archived)
    ))) == 3


def test_missing_explicit_selectors_remain_partial_and_matching_is_by_namespace(provider):
    result = provider.resolve(Request(
        "study", "geo", accession="GSE91", distribution="submitted",
        members=("arbitrary.fastq.gz", "missing.fastq.gz"),
        runs=("ERR101", "ERR102", "ERR103"), samples=("ERS311", "SAMEA411"),
        include=("*.gz", "missing/*"),
    ), policy=_POLICY)
    distribution, = result.distributions
    assert distribution.source.accession == "ERR101"
    assert result.status is ResolutionStatus.PARTIAL
    assert result.diagnostics[0].code is ErrorCode.RESOLUTION_INCOMPLETE

    mismatch = provider.resolve(Request(
        "study", "geo", accession="GSE91", samples=("ERS311", "SAMEA412"),
    ), policy=_POLICY)
    assert mismatch.status is ResolutionStatus.UNAVAILABLE
    assert mismatch.distributions == ()


def test_distributions_linked_to_multiple_geo_samples_remain_selectable(provider):
    @dataclass(frozen=True)
    class GeoReadRelation(ReadRelation):
        geo_samples: tuple[str, ...] = ()

    archive = provider.records[0]
    provider.records = (replace(archive, reads=GeoReadRelation(run="ERR101", geo_samples=("GSM31", "GSM32"))),)
    request = Request("study", "geo", accession="GSE91", samples=("GSM31", "GSM32"))
    resolution = provider.resolve(request, policy=_POLICY)
    assert resolution.status is ResolutionStatus.COMPLETE
    distribution, = resolution.distributions
    assert distribution.reads.geo_sample is None
    assert "geo_sample" not in distribution.source.metadata


def test_request_expectations_have_independent_provenance_and_never_choose_among_members(provider):
    request = Request("study", "geo", accession="GSE91", expected_checksums={"sha256": "a" * 64}, output="renamed.gz")
    result = provider.resolve(request, policy=_POLICY)
    assert result.status is ResolutionStatus.UNKNOWN
    assert result.diagnostics[0].code is ErrorCode.SOURCE_AMBIGUOUS
    assert not result.distributions

    selected = replace(request, distribution="submitted", runs=("ERR101",))
    member, = provider.resolve(selected, policy=_POLICY).distributions
    assert member.suggested_path == "renamed.gz"
    assert member.evidence.checksums == (
        ChecksumEvidence("md5", "1" * 32, EvidenceBasis.CURRENT_UPSTREAM),
        ChecksumEvidence("sha256", "a" * 64, EvidenceBasis.USER_EXPECTATION),
    )
    assert member.source.checksums == {"md5": "1" * 32}
    conflict = provider.resolve(replace(selected, expected_checksums={"md5": "0" * 32}), policy=_POLICY)
    assert conflict.diagnostics[0].code is ErrorCode.CONTENT_MISMATCH


def test_alias_and_proposed_placement_round_trip_through_pending(tmp_path, provider):
    request = Request(
        "study", "geo_reads", accession="GSE91", distribution="submitted", runs=("ERR101", "ERR102"),
        members=("arbitrary.fastq.gz",), placement="reads",
    )
    result = provider.resolve(request, policy=_POLICY)
    intent = Intent((request,))
    identifiers = initial_logical_input_ids(
        LogicalInputOrigin(request.key, item.source, item.suggested_path)
        for item in result.distributions
    )
    inputs = tuple(
        LogicalInput(identifier, member.suggested_path, (member.source,))
        for identifier, member in zip(identifiers, result.distributions, strict=True)
    )
    pending = PendingResolution(inputs, (RequestResolution(request.key, request.fingerprint, identifiers),), intent.fingerprint)
    write_intent(tmp_path / "mona.toml", intent)
    files = ProjectFiles(tmp_path)
    transaction = ProjectJournal()
    PendingController(transaction).adopt(load_project(files, transaction), pending)
    reopened = load_project(files, transaction)
    assert reopened.pending.inputs == pending.inputs
    assert reopened.intent.requests == intent.requests


def test_concrete_inspection_reports_checksum_change_and_never_substitutes_formats(provider):
    member = provider.records[0]
    prior = replace(member.source, checksums={"md5": "4" * 32})
    changed, = provider.inspect((prior,), policy=_POLICY)
    assert changed.status is UpstreamStatus.CHECKSUM_CHANGED
    assert changed.current == member
    assert changed.source == prior
    absent = replace(prior, distribution="sra")
    missing, = provider.inspect((absent,), policy=_POLICY)
    assert missing.status is UpstreamStatus.DISTRIBUTION_REMOVED
    assert missing.current is None


def test_runtime_locator_keeps_signatures_out_of_portable_definitions_and_public_filtering(provider):
    temporary = f"{_ORIGIN}/transfer?token=private-example"
    provider.positions = (
        TransportLocation(temporary, '"validator"'),
        TransportLocation(f"{_ORIGIN}/internal", anonymous=False),
        TransportLocation("http://127.0.0.1/private"),
    )
    source = provider.records[0].source
    location, = provider.locate(source, policy=_POLICY, public_only=True)
    assert location.url == temporary
    assert "private-example" not in repr(location)
    assert "validator" not in repr(location).replace("representation_validator", "")
    assert "private-example" not in json.dumps(source.to_dict())
    assert len(provider.locate(source, policy=_POLICY)) == 2


@pytest.mark.parametrize(
    ("status", "code"),
    [(403, ErrorCode.PRIVACY_RESTRICTION), (404, ErrorCode.TARGET_NOT_FOUND), (410, ErrorCode.TARGET_NOT_FOUND)],
)
def test_metadata_failures_are_structured_and_redacted(status, code):
    def handler(request):
        assert request.method == "HEAD"
        return httpx.Response(status)

    with default_registry(transport=httpx.MockTransport(handler)) as registry:
        request = Request("url-data", "url", url=f"{_ORIGIN}/hidden-path")
        result = registry.resolve(request, policy=_POLICY)
        assert result.diagnostics[0].code is code
        assert "hidden-path" not in result.diagnostics[0].message


def test_metadata_blocks_private_redirects_at_every_hop():
    calls = []

    def redirect(request):
        calls.append(request.method)
        return httpx.Response(302, headers={"location": "http://127.0.0.1/?token=private-example"})

    with default_registry(transport=httpx.MockTransport(redirect)) as registry:
        request = Request("redirect", "url", url=f"{_ORIGIN}/mutable.gz")
        result = registry.resolve(request, policy=ExecutionPolicy(allow_download=False))
        assert not result.distributions
        assert result.diagnostics[0].code is ErrorCode.PRIVACY_RESTRICTION
        assert "private-example" not in result.diagnostics[0].message
        assert calls == ["HEAD"]


@pytest.fixture
def local_metadata_http():
    headers = json.loads(_CATALOGUE.with_name("http_metadata.json").read_text())
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_HEAD(self):
            calls.append((self.command, self.path, self.headers.get("Accept-Encoding")))
            self.send_response(200)
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            with httpx.HTTPTransport(trust_env=False) as network:
                def local_response(request):
                    # Route the public fixture hostname into the local socket without DNS.
                    local = request.url.copy_with(scheme="http", host="127.0.0.1", port=server.server_port)
                    return network.handle_request(httpx.Request(request.method, local, headers=request.headers))

                yield httpx.MockTransport(local_response), calls
        finally:
            server.shutdown()
            thread.join()


def test_local_http_head_provides_current_size_and_digest_without_downloading(local_metadata_http):
    transport, calls = local_metadata_http
    with default_registry(transport=transport) as registry:
        request = Request("direct", "url", url=f"{_ORIGIN}/data.bin")
        member, = registry.resolve(request, policy=ExecutionPolicy(allow_download=False)).distributions
        assert member.evidence.size == 3
        checksum, = member.evidence.checksums
        assert checksum == ChecksumEvidence(
            "sha256", hashlib.sha256(b"abc").hexdigest(),
            EvidenceBasis.CURRENT_UPSTREAM,
        )
        assert calls == [("HEAD", "/data.bin", "identity")]


def test_adoption_engine_with_real_registry_measures_a_renamed_public_file(tmp_path, local_metadata_http):
    transport, calls = local_metadata_http
    file = tmp_path / "renamed.bin"
    file.write_bytes(b"abc")
    url = f"{_ORIGIN}/data.bin"
    inventory = Path("files.csv")
    (tmp_path / inventory).write_text(f"path,url\n{file.name},{url}\n")
    with default_registry(transport=transport) as registry:
        engine = GenericAdoptionEngine(registry, allow_url_metadata=True)
        assert isinstance(engine, AdoptionEngine)
        plan = engine.plan(AdoptionInput(tmp_path, metadata_files=(inventory,)), policy=_POLICY)
        match, = plan.matches
        assert match.disposition is AdoptionDisposition.PUBLIC
        assert match.entry.relation is AdoptionRelation.RENAMED
        assert match.source.url == url
        assert match.content == Content.from_bytes(b"abc")
        snapshot = engine.adopt(plan, policy=_POLICY)
        member, = snapshot.inputs
        assert member.path == "renamed.bin"
        assert member.content == match.content
        assert file.read_bytes() == b"abc"
        assert calls == [("HEAD", "/data.bin", "identity")] * 2
