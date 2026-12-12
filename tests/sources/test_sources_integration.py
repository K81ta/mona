import gzip
import json
from hashlib import md5
from pathlib import Path

import httpx
import pytest

from mona.contracts.common import ExecutionPolicy
from mona.contracts.diagnostics import ErrorCode
from mona.contracts.sources import (
    EvidenceBasis,
    ReadRole,
    RelationBasis,
    ResolutionStatus,
    UpstreamStatus,
)
from mona.core.canonical import ValidationError
from mona.core.intent import (
    Intent,
    IntentBinding,
    IntentChild,
    IntentSelection,
    Request,
    dumps_intent,
    loads_intent,
)
from mona.core.models import (
    Content,
    LogicalInput,
    LogicalInputOrigin,
    initial_logical_input_id,
)
from mona.core.pending import PendingResolution, validate_pending_context
from mona.core.snapshot import RequestResolution, dumps_snapshot, loads_snapshot
from mona.sources import default_registry
from mona.sources.correspondence import read_correspondence
from mona.sources.reference_set import AssemblyStatus, reference_set

_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "sources" / "correspondence" / "integration"
_METADATA_ONLY = ExecutionPolicy(allow_download=False)


def _md5(data):
    return md5(data, usedforsecurity=False).hexdigest()


@pytest.fixture
def archive():
    recorded = json.loads((_FIXTURE / "archive_members.json").read_text())
    bodies = {}
    paths = {}
    rows = []
    for item in recorded["runs"]:
        row = dict(item["metadata"])
        run = row["run_accession"]
        for distribution in ("fastq", "submitted"):
            entries = [(member, gzip.compress(value.encode(), mtime=0))
                       for member, value in item.get(distribution, {}).items()]
            for member, data in entries:
                path = f"/vol1/{distribution}/{run}/{member}"
                bodies["ftp.sra.ebi.ac.uk", path] = data
                paths[run, distribution, member] = path
            row[f"{distribution}_ftp"] = ";".join("ftp.sra.ebi.ac.uk" + paths[run, distribution, member]
                                                  for member, _ in entries)
            row[f"{distribution}_md5"] = ";".join(_md5(data) for _, data in entries)
            row[f"{distribution}_bytes"] = ";".join(str(len(data)) for _, data in entries)
        rows.append(row)

    manifests = {}
    for release, entries in recorded["gencode"].items():
        directory = f"/pub/databases/gencode/Gencode_human/release_{release}"
        checksums = []
        for member, value in entries.items():
            data = gzip.compress(value.encode(), mtime=0)
            bodies["ftp.ebi.ac.uk", f"{directory}/{member}"] = data
            checksums.append(f"{_md5(data)}  {member}")
        manifests[f"{directory}/MD5SUMS"] = "\n".join(checksums)

    samples = (_FIXTURE / "geo_samples.soft").read_text()
    requests = []

    def response(request):
        host, path, params = request.url.host, request.url.path, request.url.params
        requests.append((request.method, host, path))
        if (host, path) == ("www.ncbi.nlm.nih.gov", "/geo/query/acc.cgi"):
            match params["acc"], params["targ"]:
                case "GSE101", "self":
                    return httpx.Response(200, text=(_FIXTURE / "geo_series.soft").read_text())
                case "GSE101", "gsm":
                    return httpx.Response(200, text=samples)
                case "GSM101", "self":
                    return httpx.Response(200, text=samples.split("^SAMPLE = GSM102")[0])
                case "GSM999", "self":
                    return httpx.Response(200, text="^SAMPLE = GSM999\n")
                case "GSE202", "self":
                    return httpx.Response(200, text="^SERIES = GSE202\n!Series_sample_id = GSM111\n!Series_sample_id = GSM112\n")
                case "GSE202", "gsm":
                    return httpx.Response(200, text=(
                        "^SAMPLE = GSM111\n!Sample_relation = SRA: ERX201\n"
                        "^SAMPLE = GSM112\n!Sample_relation = SRA: ERX201\n"
                    ))
        if (host, path) == ("www.ebi.ac.uk", "/ena/portal/api/filereport"):
            return httpx.Response(200, json=[row for row in rows if params["accession"] in row.values()])
        if (host, path) == ("eutils.ncbi.nlm.nih.gov", "/entrez/eutils/efetch.fcgi"):
            assert params["id"] == "ERR101"
            return httpx.Response(200, content=(_FIXTURE / "sra_package.xml").read_bytes())
        if (host, path) == ("www.gencodegenes.org", "/human/releases.html"):
            return httpx.Response(200, text=(_FIXTURE / "gencode_releases.html").read_text())
        if host == "ftp.ebi.ac.uk" and path in manifests:
            return httpx.Response(200, text=manifests[path])
        if (host, path) in bodies:
            data = bodies[host, path]
            if request.method == "HEAD":
                return httpx.Response(200, headers={"Content-Length": str(len(data))})
            return httpx.Response(200, content=data)
        pytest.fail(f"Unrecorded fixture request {request.method} {request.url}")

    with default_registry(transport=httpx.MockTransport(response)) as registry:
        yield registry, requests, bodies, response


def _resolved_inputs(intent, registry):
    resolutions = {request.key: registry.resolve(request, policy=_METADATA_ONLY) for request in intent.requests}
    if any(result.status is not ResolutionStatus.COMPLETE for result in resolutions.values()):
        raise ValidationError("A complete distribution selection is required to adopt membership.")
    by_request = {}
    for request in intent.requests:
        by_request[request.key] = tuple(
            LogicalInput(initial_logical_input_id(LogicalInputOrigin(
                request.key, item.source, item.suggested_path, item.occurrence_key,
            )), item.suggested_path, (item.source,))
            for item in resolutions[request.key].distributions
        )
    selections, bindings = intent.resolve_relationships(by_request)
    records = tuple(RequestResolution(request.key, request.fingerprint,
                                      tuple(item.id for item in by_request[request.key])) for request in intent.requests)
    pending = PendingResolution(tuple(item for inputs in by_request.values() for item in inputs), records,
                                intent.fingerprint, selections=selections, bindings=bindings)
    marked = intent.with_pending(pending.pending_id, pending.record_id)
    validate_pending_context(pending, marked, None)
    return pending, resolutions


def _transfer_bytes(registry, inbound, response):
    provider = registry.get(inbound.provider)
    location, = provider.locate(inbound, policy=_METADATA_ONLY, public_only=True)
    with httpx.Client(transport=httpx.MockTransport(response)) as transfer:
        result = transfer.get(location.url)
    assert result.is_success
    assert _md5(result.content) == inbound.checksums["md5"]
    return result.content


def test_at26_geo_archive_to_pending_and_complete_snapshot(archive):
    registry, requests, bodies, response = archive
    incomplete = registry.resolve(Request("all", "geo", accession="GSE101"), policy=_METADATA_ONLY)
    assert incomplete.status is ResolutionStatus.PARTIAL
    assert {item.source.accession for item in incomplete.distributions} == {"ERR101", "ERR102"}
    assert any(diagnostic.code is ErrorCode.SOURCE_UNAVAILABLE for diagnostic in incomplete.diagnostics)
    with pytest.raises(ValidationError, match="complete distribution selection"):
        _resolved_inputs(Intent((Request("all", "geo", accession="GSE101"),)), registry)
    members = ("ERR101_1.fastq.gz", "ERR101_2.fastq.gz")
    intent = loads_intent(dumps_intent(Intent(
        requests=(Request("reads", "geo", accession="GSE101", distribution="ena_fastq", placement="sequencing",
                          members=members, runs=("ERR101",), samples=("GSM101", "ERS301", "SAMEA501"),
                          include=("*.fastq.gz",), exclude=("ERR101.fastq.gz",)),),
        selections=(IntentSelection("sequence", ("request:reads",)),),
        bindings=(
            IntentBinding("pair", "Pair", (IntentChild("R1", f"request:reads#{members[0]}"),
                                           IntentChild("R2", f"request:reads#{members[1]}"))),
            IntentBinding("sequencing-run", "Run", (IntentChild("pair", "pair"),)),
            IntentBinding("sample", "Sample", (IntentChild("run", "sequencing-run"),),
                          sample_key="lab-sample", label="A declared analysis sample"),
        ),
    )))
    pending, resolutions = _resolved_inputs(intent, registry)
    assert not any(method == "GET" and (host, path) in bodies for method, host, path in requests)
    assert len(pending.unpinned) == 2
    report = read_correspondence(resolutions["reads"], request=intent.requests[0], inputs=pending.inputs,
                                 bindings=pending.bindings)
    group, = report.groups
    pair, = group.pairs
    assert (pair.r1.declared.sample_key, pair.r2.declared.role, pair.basis) == (
        "lab-sample", "R2", RelationBasis.ARCHIVE_METADATA,
    )
    assert pair.r1.source.provider == "ena"
    assert pair.r1.source.metadata["geo_series"] == "GSE101"
    assert pair.r1.source.metadata["geo_sample"] == "GSM101"
    assert pair.r1.source.metadata["archive_sample"] == "ERS301"
    assert pair.r1.source.metadata["biosample"] == "SAMEA501"
    assert pair.r1.source.metadata["bioproject"] == "PRJEB601"
    assert pair.r1.source.metadata["experiment"] == "ERX201"
    assert pair.r1.logical_input.role == "file"
    assert pair.r1.logical_input.path == f"sequencing/{members[0]}"

    first, second = pending.inputs
    pending = pending.pin({first.id: Content.from_bytes(_transfer_bytes(registry, first.sources[0], response))})
    with pytest.raises(ValidationError):
        pending.promote()
    partial = pending.partial_snapshot((first.id,))
    assert any(binding.kind == "PartialPair" for binding in partial.bindings)
    pending = pending.pin({second.id: Content.from_bytes(_transfer_bytes(registry, second.sources[0], response))})
    snapshot = pending.promote()
    portable = loads_snapshot(dumps_snapshot(snapshot))
    assert portable == snapshot
    assert portable.selections[0].members == tuple(item.id for item in portable.inputs)
    frozen = read_correspondence(inputs=portable.inputs, bindings=portable.bindings)
    archived_pair, = frozen.groups[0].pairs
    assert archived_pair.key == pair.key and archived_pair.basis == pair.basis
    assert frozen.groups[0].library_layout == group.library_layout
    for item in portable.inputs:
        source, = item.sources
        observed, = registry.get(source.provider).inspect((source,), policy=_METADATA_ONLY)
        assert observed.status is UpstreamStatus.AVAILABLE
        assert observed.source == source
        assert observed.source.metadata["geo_series"] == "GSE101"
        assert observed.source.metadata["geo_sample"] == "GSM101"
        current_source = observed.current.source
        assert (current_source.provider, current_source.accession, current_source.distribution, current_source.member) == (
            source.provider, source.accession, source.distribution, source.member,
        )
        assert current_source.checksums == source.checksums
        assert observed.current.evidence.size == item.content.size
        assert current_source.metadata["experiment"] == source.metadata["experiment"]
        assert {"geo_series", "geo_sample"}.isdisjoint(current_source.metadata)
        assert observed.current.reads.geo_samples == ()
        assert item.content == Content.from_bytes(_transfer_bytes(registry, source, response))


@pytest.mark.parametrize(("provider", "accession", "origin_field"), [
    ("ena", "ERR101", "run"), ("ena", "ERX201", "experiment"), ("ena", "ERS301", "archive_sample"),
    ("ena", "SAMEA501", "biosample"), ("ena", "ERP401", "bioproject"), ("ena", "PRJEB601", "bioproject"),
    ("geo", "GSM101", "geo_sample"), ("ncbi_sra", "ERR101", "run"),
])
def test_selector_namespaces_and_origin_survive_pending_context(archive, provider, accession, origin_field):
    registry, _, bodies, _ = archive
    member = "ERR101_1.fastq.gz"
    checksum = _md5(bodies["ftp.sra.ebi.ac.uk", f"/vol1/fastq/ERR101/{member}"])
    intent = Intent((Request("file", provider, accession=accession, distribution="ena_fastq", members=(member,),
                             expected_checksums={"md5": checksum}, output="reads/renamed.fq.gz"),))
    pending, resolutions = _resolved_inputs(intent, registry)
    item, = pending.inputs
    source, = item.sources
    assert item.content is None
    assert source.metadata[origin_field] == accession
    assert source.provider == "ena"
    distribution, = resolutions["file"].distributions
    assert {entry.basis for entry in distribution.evidence.checksums} == {
        EvidenceBasis.CURRENT_UPSTREAM, EvidenceBasis.USER_EXPECTATION,
    }


def test_at06_same_run_and_filename_keep_archive_representations_and_content_separate(archive):
    registry, _, _, response = archive
    member = "ERR101_1.fastq.gz"
    intent = Intent((
        Request("generated", "ena", accession="ERR101", distribution="ena_fastq", members=(member,), placement="fastq"),
        Request("original", "ena", accession="ERR101", distribution="submitted", members=(member,), placement="original"),
    ))
    pending, _ = _resolved_inputs(intent, registry)
    left, right = (item.sources[0] for item in pending.inputs)
    assert left.accession == right.accession == "ERR101"
    assert left.member == right.member == member
    assert {left.distribution, right.distribution} == {"ena_fastq", "submitted"}
    assert initial_logical_input_id(LogicalInputOrigin("reads", left, member)) != (
        initial_logical_input_id(LogicalInputOrigin("reads", right, member))
    )
    assert left.checksums != right.checksums
    pins = {item.id: Content.from_bytes(_transfer_bytes(registry, item.sources[0], response))
            for item in pending.inputs}
    snapshot = pending.pin(pins).promote()
    assert len(set(pins.values())) == 2
    assert {item.content for item in snapshot.inputs} == set(pins.values())
    assert all(item.sources[0].url is None for item in snapshot.inputs)


def test_at26_unrelated_submitted_mate_prefixes_have_no_common_pair_key(archive):
    registry, _, _, _ = archive
    request = Request("files", "ena", accession="ERR101", distribution="submitted",
                      members=("lab-alpha_R1.fastq.gz", "lab-beta_R2.fastq.gz"))
    resolved = registry.resolve(request, policy=_METADATA_ONLY)
    assert resolved.status == ResolutionStatus.COMPLETE
    group, = read_correspondence(resolved, request=request).groups
    assert {member.relation.role for member in group.members} == {ReadRole.R1, ReadRole.R2}
    assert all(member.relation.basis is RelationBasis.FILENAME_INFERENCE for member in group.members)
    assert group.pairs == ()
    assert len(group.unresolved) == 2


def test_at26_shared_run_retains_multiple_selected_geo_sample_links(archive):
    registry, _, _, _ = archive
    request = Request("files", "geo", accession="GSE202", samples=("GSM111", "GSM112"))
    resolution = registry.resolve(request, policy=_METADATA_ONLY)
    report = read_correspondence(resolution, request=request)
    group, = report.groups
    assert report.status is ResolutionStatus.PARTIAL
    assert any(diagnostic.code is ErrorCode.SOURCE_AMBIGUOUS for diagnostic in report.diagnostics)
    assert all(member.relation.geo_samples == ("GSM111", "GSM112") for member in group.members)
    assert all(member.relation.geo_sample is None for member in group.members)
    assert all("geo_sample" not in member.source.metadata for member in group.members)


def test_fr34_reference_set_uses_metadata_from_real_provider(archive):
    registry, _, _, response = archive
    intent = Intent(
        requests=(
            Request("genome", "gencode", accession="46", distribution="gencode:human:46", release="46",
                    assembly="GRCh38.p14", members=("GRCh38.primary_assembly.genome.fa.gz",)),
            Request("gtf", "gencode", accession="43", distribution="gencode:human:43", release="43",
                    assembly="GRCh38.p13", members=("gencode.v43.annotation.gtf.gz",)),
        ),
        selections=(IntentSelection("ref-files", ("request:genome", "request:gtf")),),
        bindings=(IntentBinding("analysis-ref", "ReferenceSet", (IntentChild("genome", "request:genome"),
                                                                 IntentChild("annotation", "request:gtf")),
                                label="Researcher's requested set"),),
    )
    pending, _ = _resolved_inputs(intent, registry)
    snapshot = pending.pin({item.id: Content.from_bytes(_transfer_bytes(registry, item.sources[0], response))
                            for item in pending.inputs}).promote()
    declared = reference_set(snapshot.bindings[0], snapshot.inputs)
    selected = reference_set(snapshot.selections[0], snapshot.inputs)
    assert declared.association.label == "Researcher's requested set"
    assert {member.role for member in declared.members} == {"genome", "annotation"}
    assert {member.role for member in selected.members} == {"file"}
    assert declared.status is AssemblyStatus.MISMATCH
    assert selected.status is AssemblyStatus.MISMATCH
