import hashlib
import json
from pathlib import Path

import httpx
import pytest

from mona.contracts.common import ExecutionPolicy
from mona.contracts.diagnostics import ErrorCode, OperationError
from mona.contracts.sources import (
    EvidenceBasis,
    Provider,
    ReadRole,
    RelationBasis,
    ResolutionStatus,
    SearchQuery,
    UpstreamStatus,
)
from mona.core.intent import Request
from mona.core.models import Content, Source
from mona.sources.common import MetadataClient
from mona.sources.correspondence import LibraryLayout
from mona.sources.reads_provider import ReadsProvider

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "sources" / "reads"
POLICY = ExecutionPolicy()
ACCESSION_FIELDS = (
    "run_accession",
    "experiment_accession",
    "sample_accession",
    "secondary_sample_accession",
    "study_accession",
    "secondary_study_accession",
)


@pytest.fixture
def catalogues():
    rows = json.loads((FIXTURES / "ena_run_report.json").read_text())
    soft = (FIXTURES / "gse900_samples.soft").read_text()
    calls = []

    def response(request):
        calls.append(request)
        params = request.url.params
        if request.url.path.endswith("/filereport"):
            fields = params["fields"].split(",")
            return httpx.Response(
                200,
                json=[
                    {key: value for key, value in row.items() if key in fields}
                    for row in rows
                    if params["accession"] in {row.get(key) for key in ACCESSION_FIELDS}
                ],
            )
        if request.url.path.endswith("acc.cgi"):
            if params["acc"] == "GSE900":
                if params["targ"] == "self":
                    return httpx.Response(
                        200, text=(FIXTURES / "gse900_series.soft").read_text()
                    )
                return httpx.Response(200, text=soft)
            samples = ("^SAMPLE" + segment for segment in soft.split("^SAMPLE")[1:])
            return httpx.Response(
                200,
                text=next(
                    (
                        segment
                        for segment in samples
                        if segment.splitlines()[0].endswith(" " + params["acc"])
                    ),
                    "",
                ),
            )
        if request.url.path.endswith("esearch.fcgi"):
            return httpx.Response(200, text=(FIXTURES / "ncbi_esearch.xml").read_text())
        if request.url.path.endswith("efetch.fcgi"):
            return httpx.Response(
                200, text=(FIXTURES / "ncbi_experiment.xml").read_text()
            )
        if request.url.path.endswith("/retrieve"):
            return httpx.Response(
                200, json=json.loads((FIXTURES / "ncbi_sdl.json").read_text())
            )
        if request.method == "HEAD" and request.url.host.endswith(".s3.amazonaws.com"):
            return httpx.Response(403 if "hidden" in request.url.path else 200)
        raise AssertionError((request.method, request.url.host, request.url.path))

    with MetadataClient(transport=httpx.MockTransport(response)) as client:
        yield client, calls, rows


def _resolve(client, accession, *, provider="ena", **selectors):
    return ReadsProvider(provider, client).resolve(
        Request("seq", provider, accession=accession, **selectors),
        policy=POLICY,
    )


@pytest.mark.parametrize(
    ("accession", "runs"),
    [
        ("PRJNA900", {"SRR901", "SRR902", "SRR903", "SRR904", "SRR906"}),
        ("SRP900", {"SRR901", "SRR902", "SRR903", "SRR904", "SRR906"}),
        ("SAMN9001", {"SRR901", "SRR902"}),
        ("SRS9001", {"SRR901", "SRR902"}),
        ("SRX1901", {"SRR901"}),
        ("SRR901", {"SRR901"}),
    ],
)
def test_accession_selectors_and_origin(catalogues, accession, runs):
    client, _, _ = catalogues
    result = _resolve(client, accession)
    assert {d.source.accession for d in result.distributions} == runs
    for item in result.distributions:
        assert accession in {item.source.accession, *item.source.metadata.values()}
        assert item.source.provider == "ena"
        assert item.source.distribution == "ena_fastq"
        assert item.source.url is None
        assert item.evidence.size is not None
        assert item.evidence.checksums[0].basis is EvidenceBasis.CURRENT_UPSTREAM
    broad = accession in {"PRJNA900", "SRP900"}
    assert result.status is (
        ResolutionStatus.PARTIAL if broad else ResolutionStatus.COMPLETE
    )
    assert any("SRR905" in item.message for item in result.diagnostics) == broad


def test_read_roles_and_paired_run_with_arbitrary_single_member(catalogues):
    client, _, _ = catalogues
    result = _resolve(client, "PRJNA900")
    by_run = {
        run: [
            item.reads for item in result.distributions if item.source.accession == run
        ]
        for run in ("SRR901", "SRR902", "SRR903", "SRR904", "SRR906")
    }
    assert {r.role for r in by_run["SRR901"]} == {
        ReadRole.R1,
        ReadRole.R2,
        ReadRole.UNPAIRED,
    }
    assert (
        len(
            {
                r.pair_key
                for r in by_run["SRR901"]
                if r.role in {ReadRole.R1, ReadRole.R2}
            }
        )
        == 1
    )
    assert by_run["SRR902"][0].role is ReadRole.SINGLE
    assert by_run["SRR902"][0].archive_sample == by_run["SRR901"][0].archive_sample
    assert sum(r.role is ReadRole.TECHNICAL for r in by_run["SRR903"]) == 2
    assert all(r.basis is RelationBasis.ARCHIVE_METADATA for r in by_run["SRR903"])
    assert by_run["SRR904"][0].library_layout is LibraryLayout.PAIRED_END
    assert by_run["SRR904"][0].role is ReadRole.UNKNOWN
    assert by_run["SRR904"][0].pair_key is None
    assert all(r.role is ReadRole.READ and r.pair_key is None for r in by_run["SRR906"])


def test_original_and_generated_members_are_distinct(catalogues):
    client, _, _ = catalogues
    member = ("SRR901_1.fastq.gz",)
    (generated,) = _resolve(
        client, "SRR901", distribution="ena_fastq", members=member
    ).distributions
    (submitted,) = _resolve(
        client, "SRR901", distribution="submitted", members=member
    ).distributions
    assert (generated.source.accession, generated.source.member) == (
        submitted.source.accession,
        submitted.source.member,
    )
    assert generated.source.distribution != submitted.source.distribution
    assert generated.occurrence_key != submitted.occurrence_key
    assert generated.evidence.size != submitted.evidence.size
    assert generated.evidence.checksums != submitted.evidence.checksums
    assert generated.reads.basis is RelationBasis.ARCHIVE_METADATA
    assert submitted.reads.basis is RelationBasis.FILENAME_INFERENCE
    generated_bytes = (FIXTURES / "sr901_fastq.fastq.gz").read_bytes()
    submitted_bytes = (FIXTURES / "sr901_submitted.fastq.gz").read_bytes()
    assert Content.from_bytes(generated_bytes) != Content.from_bytes(submitted_bytes)
    for item, data in ((generated, generated_bytes), (submitted, submitted_bytes)):
        assert len(data) == item.evidence.size
        assert hashlib.md5(data).hexdigest() == item.source.checksums["md5"]


def test_identical_submitted_basenames_in_distinct_runs_have_distinct_placements(
    catalogues,
):
    client, _, _ = catalogues
    result = _resolve(
        client,
        "SAMN9001",
        distribution="submitted",
        include=("same.fastq.gz",),
        placement="reads",
    )
    assert result.status is ResolutionStatus.COMPLETE
    assert {item.source.member for item in result.distributions} == {"same.fastq.gz"}
    assert {item.suggested_path for item in result.distributions} == {
        "reads/SRR901/same.fastq.gz",
        "reads/SRR902/same.fastq.gz",
    }


def test_geo_series_sample_origin_and_selected_subset(catalogues):
    client, _, _ = catalogues
    broad = _resolve(client, "GSE900", provider="geo")
    assert broad.status is ResolutionStatus.PARTIAL
    assert {item.source.metadata["geo_series"] for item in broad.distributions} == {
        "GSE900"
    }
    assert {item.source.metadata.get("geo_sample") for item in broad.distributions} == {
        "GSM901",
        "GSM902",
        "GSM903",
        "GSM905",
    }
    chosen = _resolve(
        client,
        "GSE900",
        provider="geo",
        samples=("GSM901", "SAMN9001"),
        runs=("SRR902",),
    )
    assert chosen.status is ResolutionStatus.COMPLETE
    (one,) = chosen.distributions
    assert (one.reads.geo_series, one.reads.geo_sample) == ("GSE900", "GSM901")
    sample = _resolve(client, "GSM901", provider="geo")
    assert sample.status is ResolutionStatus.COMPLETE
    assert {member.source.accession for member in sample.distributions} == {
        "SRR901",
        "SRR902",
    }
    assert all(
        member.source.metadata["geo_series"] == "GSE900"
        for member in sample.distributions
    )


def test_ncbi_originals_preserve_accessions_and_partial_inventory(catalogues):
    client, calls, _ = catalogues
    result = _resolve(client, "PRJNA914", provider="ncbi", distribution="submitted")
    assert result.status is ResolutionStatus.PARTIAL
    r1, r2 = result.distributions
    assert (r1.source.provider, r1.source.accession) == ("ncbi", "SRR914")
    assert r1.source.metadata["bioproject"] == "PRJNA914"
    assert r1.source.metadata["biosample"] == "SAMN914"
    assert (r1.reads.archive_sample, r1.reads.experiment) == ("SRS914", "SRX914")
    assert (r1.reads.role, r2.reads.role) == (ReadRole.R1, ReadRole.R2)
    assert r1.reads.basis is RelationBasis.FILENAME_INFERENCE
    assert {item.algorithm for item in r1.evidence.checksums} == {"md5", "sha256"}
    chosen = _resolve(
        client,
        "SAMN914",
        provider="ncbi",
        distribution="submitted",
        members=("custom-R1.fastq.gz",),
        output="sample/R1.fastq.gz",
    )
    assert chosen.status is ResolutionStatus.COMPLETE
    assert chosen.distributions[0].suggested_path == "sample/R1.fastq.gz"
    assert any(request.url.path.endswith("/esearch.fcgi") for request in calls)


def test_ncbi_sdl_public_locator_keeps_runtime_signature_out_of_serialized_source(
    catalogues,
):
    client, _, _ = catalogues
    provider = ReadsProvider("ncbi", client)
    assert isinstance(provider, Provider)
    (found,) = _resolve(
        client, "SRR914", provider="ncbi", distribution="sra"
    ).distributions
    assert found.source.member == "SRR914.sra"
    assert found.source.url is None
    (observed,) = provider.inspect((found.source,), policy=POLICY)
    assert observed.status is UpstreamStatus.AVAILABLE
    (location,) = provider.locate(found.source, policy=POLICY, public_only=True)
    assert "runtime-only" in location.url
    assert "runtime-only" not in repr(location)
    assert "runtime-only" not in repr(found)
    assert location.anonymous


def test_search_cursor_uses_public_runs_and_retains_unavailable_reasons(catalogues):
    client, _, _ = catalogues
    provider = ReadsProvider("ena", client)
    first = provider.search(SearchQuery("PRJNA900", limit=2), policy=POLICY)
    assert [hit.accession for hit in first.hits] == ["SRR901", "SRR902"]
    assert first.next_cursor == "2"
    assert any("SRR905" in d.message for d in first.diagnostics)
    second = provider.search(
        SearchQuery("PRJNA900", cursor=first.next_cursor, limit=2), policy=POLICY
    )
    assert [hit.accession for hit in second.hits] == ["SRR903", "SRR904"]
    invalid = provider.search(SearchQuery("PRJNA900", cursor="bogus"), policy=POLICY)
    assert invalid.diagnostics[0].code is ErrorCode.INVALID_ARGUMENT


def test_concrete_inspect_changes_without_reevaluating_group(catalogues):
    client, calls, rows = catalogues
    provider = ReadsProvider("ena", client)
    request = Request(
        "what",
        "ena",
        accession="PRJNA900",
        members=("SRR901_1.fastq.gz",),
        runs=("SRR901",),
    )
    source = provider.resolve(request, policy=POLICY).distributions[0].source
    parts = rows[0]["fastq_md5"].split(";")
    rows[0]["fastq_md5"] = ";".join(["f" * 32, *parts[1:]])
    calls.clear()
    (observation,) = provider.inspect((source,), policy=POLICY)
    assert observation.status is UpstreamStatus.CHECKSUM_CHANGED
    assert {call.url.params["accession"] for call in calls} == {"SRR901"}
    missing = Source("ena", "SRR901", "ena_fastq", "absent.fastq.gz")
    (observation,) = provider.inspect((missing,), policy=POLICY)
    assert observation.status is UpstreamStatus.DISTRIBUTION_REMOVED


def test_offline_provider_does_not_connect(catalogues):
    client, calls, _ = catalogues
    policy = ExecutionPolicy(offline=True)
    provider = ReadsProvider("ena", client)
    source = Source("ena", "SRR901", "ena_fastq", "SRR901_1.fastq.gz")
    operation = provider.resolve(Request("x", "ena", accession="SRR901"), policy=policy)
    assert operation.diagnostics[0].code is ErrorCode.OFFLINE
    assert (
        provider.search(SearchQuery("SRR901"), policy=policy).diagnostics[0].code
        is ErrorCode.OFFLINE
    )
    assert (
        provider.inspect((source,), policy=policy)[0].diagnostics[0].code
        is ErrorCode.OFFLINE
    )
    with pytest.raises(OperationError) as exc:
        provider.locate(source, policy=policy)
    assert exc.value.diagnostic.code is ErrorCode.OFFLINE
    assert calls == []


def test_unrecognized_ena_role_field_keeps_official_layout_and_sample_fields():
    row = json.loads((FIXTURES / "ena_run_report.json").read_text())[0]
    calls = []

    def response(request):
        fields = request.url.params["fields"].split(",")
        calls.append(fields)
        if "fastq_file_role" in fields:
            return httpx.Response(400)
        return httpx.Response(
            200, json=[{key: value for key, value in row.items() if key in fields}]
        )

    with MetadataClient(transport=httpx.MockTransport(response)) as client:
        contents = _resolve(client, "SRR901").distributions

    assert len(calls) == 2
    assert {"library_layout", "study_accession", "secondary_sample_accession"} <= set(
        calls[1]
    )
    assert {item.reads.archive_sample for item in contents} == {"SRS9001"}
    assert {item.reads.role for item in contents} == {
        ReadRole.R1,
        ReadRole.R2,
        ReadRole.UNPAIRED,
    }
    assert all(item.reads.basis is RelationBasis.ARCHIVE_METADATA for item in contents)


def test_corrupt_ena_record_reports_partial_study_without_dropping_good_run():
    row = json.loads((FIXTURES / "ena_run_report.json").read_text())[0]
    second = {
        "run_accession": "SRR777",
        "study_accession": "PRJNA777",
        "fastq_ftp": "ftp.sra.ebi.ac.uk/vol1/fastq/SRR777/SRR777.fastq.gz",
    }

    def response(_request):
        return httpx.Response(200, json=[second, row])

    with MetadataClient(transport=httpx.MockTransport(response)) as client:
        distribution_set = _resolve(client, "PRJNA900")

    assert distribution_set.status is ResolutionStatus.PARTIAL
    assert {item.source.accession for item in distribution_set.distributions} == {
        "SRR901"
    }
    assert any(
        item.code is ErrorCode.SOURCE_UNVERIFIED and "SRR777" in item.message
        for item in distribution_set.diagnostics
    )


def test_shared_geo_run_retains_both_links_without_choosing_sample():
    row = json.loads((FIXTURES / "ena_run_report.json").read_text())[0]

    def response(request):
        if request.url.path.endswith("/filereport"):
            assert request.url.params["accession"] == "SRR901"
            return httpx.Response(200, json=[row])
        if request.url.params["targ"] == "self":
            return httpx.Response(
                200,
                text=(
                    "^SERIES = GSE10\n!Series_sample_id = GSM1\n"
                    "!Series_sample_id = GSM2\n!Series_relation = SRA: SRP900\n"
                ),
            )
        return httpx.Response(
            200,
            text=(
                "^SAMPLE = GSM1\n!Sample_relation = SRA: SRR901\n"
                "^SAMPLE = GSM2\n!Sample_relation = SRA: SRR901\n"
            ),
        )

    with MetadataClient(transport=httpx.MockTransport(response)) as client:
        shared = _resolve(client, "GSE10", provider="geo", samples=("GSM1", "GSM2"))
        chosen = _resolve(client, "GSE10", provider="geo", samples=("GSM2",))

    assert shared.status is ResolutionStatus.PARTIAL
    assert any(item.code is ErrorCode.SOURCE_AMBIGUOUS for item in shared.diagnostics)
    assert all(
        item.reads.geo_samples == ("GSM1", "GSM2") for item in shared.distributions
    )
    assert all(item.reads.geo_sample is None for item in shared.distributions)
    assert all(item.source.to_dict()["geo_samples"] == ["GSM1", "GSM2"] for item in shared.distributions)
    assert all(item.source.to_dict()["geo_series_accessions"] == ["GSE10"] for item in shared.distributions)
    assert chosen.status is ResolutionStatus.COMPLETE
    assert all(item.reads.geo_sample == "GSM2" for item in chosen.distributions)


def test_sdl_privacy_diagnostic_for_denied_normalized_member():
    def response(request):
        if request.url.path.endswith("/retrieve"):
            return httpx.Response(
                200, json={"result": [{"bundle": "SRR914", "status": 403}]}
            )
        return httpx.Response(404)

    with MetadataClient(transport=httpx.MockTransport(response)) as client:
        result = _resolve(client, "SRR914", provider="ncbi", distribution="sra")
        source = Source("ncbi", "SRR914", "sra", "SRR914.sra")
        provider = ReadsProvider("ncbi", client)
        with pytest.raises(OperationError) as exc:
            provider.locate(source, policy=POLICY, public_only=True)
    assert not result.distributions and result.status is ResolutionStatus.UNAVAILABLE
    assert any(
        item.code is ErrorCode.PRIVACY_RESTRICTION for item in result.diagnostics
    )
    assert exc.value.diagnostic.code is ErrorCode.PRIVACY_RESTRICTION


def test_original_roles_do_not_create_archive_pairs_by_coincidence():
    row = json.loads((FIXTURES / "ena_run_report.json").read_text())[0]
    row.update(
        submitted_ftp="ftp.sra.ebi.ac.uk/reads/SRR901/laneA-R1.fq.gz;ftp.sra.ebi.ac.uk/reads/SRR901/laneB-R2.fq.gz",
        submitted_md5="",
        submitted_bytes="",
        submitted_file_role="read1;read2",
    )

    def response(_request):
        return httpx.Response(200, json=[row])

    with MetadataClient(transport=httpx.MockTransport(response)) as client:
        resolved = _resolve(client, "SRR901", distribution="submitted")
    r1, r2 = (item.reads for item in resolved.distributions)
    assert (r1.role, r2.role) == (ReadRole.R1, ReadRole.R2)
    assert r1.basis is r2.basis is RelationBasis.ARCHIVE_METADATA
    assert r1.pair_basis is r2.pair_basis is RelationBasis.FILENAME_INFERENCE
    assert r1.pair_key != r2.pair_key


def test_sdl_can_locate_exact_public_run_missing_in_catalogue_mirrors():
    sdl = json.loads((FIXTURES / "ncbi_sdl.json").read_text())

    def response(request):
        if request.url.path.endswith("/retrieve"):
            return httpx.Response(200, json=sdl)
        return httpx.Response(404)

    with MetadataClient(transport=httpx.MockTransport(response)) as client:
        result = _resolve(client, "SRR914", provider="ncbi", distribution="sra")

    assert result.status is ResolutionStatus.COMPLETE
    (only,) = result.distributions
    assert only.source.accession == "SRR914"
    assert only.reads.library_layout is LibraryLayout.UNKNOWN


def test_concrete_inspect_does_not_copy_old_geo_links_into_current_evidence(catalogues):
    client, calls, _ = catalogues
    selected = _resolve(client, "GSM901", provider="geo", runs=("SRR902",))
    (distribution,) = selected.distributions
    source = distribution.source
    assert source.metadata["geo_sample"] == "GSM901"
    calls.clear()
    (observation,) = ReadsProvider("ena", client).inspect((source,), policy=POLICY)
    assert observation.status is UpstreamStatus.AVAILABLE
    assert observation.source.metadata["geo_sample"] == "GSM901"
    assert observation.current.reads.geo_sample is None
    assert observation.current.reads.geo_series is None
    assert "geo_sample" not in observation.current.source.metadata
    assert "geo_series" not in observation.current.source.metadata
    assert len(calls) == 1 and calls[0].url.params["accession"] == "SRR902"


def test_sample_selection_preserves_uncertainty_from_missing_accession():
    rows = json.loads((FIXTURES / "ena_run_report.json").read_text())
    del rows[2]["secondary_sample_accession"]

    def response(_request):
        return httpx.Response(200, json=rows)

    with MetadataClient(transport=httpx.MockTransport(response)) as client:
        ambiguous = _resolve(client, "PRJNA900", samples=("SRS9001",))
        excluded = _resolve(client, "PRJNA900", samples=("SRS9001", "SAMN9001"))

    assert {item.source.accession for item in ambiguous.distributions} == {
        "SRR901",
        "SRR902",
    }
    assert ambiguous.status is ResolutionStatus.PARTIAL
    assert any(
        item.code is ErrorCode.SOURCE_UNVERIFIED and "SRR903" in item.message
        for item in ambiguous.diagnostics
    )
    assert excluded.status is ResolutionStatus.COMPLETE
