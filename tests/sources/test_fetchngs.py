from __future__ import annotations

import base64
import json
import shutil
from pathlib import Path

import pytest

from mona.contracts.common import ExecutionPolicy
from mona.contracts.diagnostics import ErrorCode, OperationError
from mona.contracts.sources import (
    AdoptionAdapter,
    AdoptionDisposition,
    AdoptionFormat,
    AdoptionInput,
    AdoptionRelation,
    ChecksumEvidence,
    Distribution,
    DistributionEvidence,
    EvidenceBasis,
    ReadRole,
)
from mona.core.models import Content, Source
from mona.sources.adapters.fetchngs import FetchngsAdapter
from mona.sources.adoption import GenericAdoptionEngine

FIXTURES = Path(__file__).parents[1] / "fixtures/sources/fetchngs"
POLICY = ExecutionPolicy(offline=True, allow_download=False, allow_copy=False, write_cache=False)


def _inputs(tmp_path, version):
    root = tmp_path / version
    shutil.copytree(FIXTURES / version, root)
    payloads = {
        path: base64.b64decode(value) for path, value in json.loads((root / "payloads.json").read_text()).items()
    }
    for name, payload in payloads.items():
        filename = root / name
        filename.parent.mkdir(parents=True, exist_ok=True)
        filename.write_bytes(payload)
    distributions = tuple(
        Distribution(
            Source("ena", row["run"], "ena_fastq", row["member"]),
            DistributionEvidence(row["size"], (ChecksumEvidence("md5", row["md5"], EvidenceBasis.CURRENT_UPSTREAM),)),
        )
        for row in json.loads((root / "public.json").read_text())
    )
    return root, payloads, distributions


def test_fetchngs_1x_records_renames_multiple_runs_and_missing_evidence(tmp_path):
    root, payloads, upstream = _inputs(tmp_path, "v1")
    assert isinstance(FetchngsAdapter(), AdoptionAdapter)
    engine = GenericAdoptionEngine(distributions=upstream)
    request = AdoptionInput(root)
    assert engine.probe(request) == (AdoptionFormat.FETCHNGS_1,)
    plan = engine.plan(request, policy=POLICY)
    by_name = {Path(match.entry.path).name: match for match in plan.matches}
    first = by_name["SRX201000_SRR101001_1.fastq.gz"]
    second = by_name["SRX201000_SRR101001_2.fastq.gz"]
    assert (first.entry.reads.role, second.entry.reads.role) == (ReadRole.R1, ReadRole.R2)
    assert first.entry.relation is second.entry.relation is AdoptionRelation.RENAMED
    assert first.disposition is second.disposition is AdoptionDisposition.PUBLIC
    assert first.source.member == "SRR101001_1.fastq.gz"
    assert {proof.basis for proof in first.entry.declared_checksums} == {
        EvidenceBasis.HISTORICAL_RECORD, EvidenceBasis.CURRENT_UPSTREAM,
    }
    single = by_name["SRR101002.fastq.gz"]
    assert single.entry.reads.role is ReadRole.SINGLE
    assert single.entry.relation is AdoptionRelation.DISTRIBUTION_MATCH
    sparse = by_name["SRX201001_SRR101003.fastq.gz"]
    assert sparse.entry.reads.run != single.entry.reads.run
    assert sparse.entry.reads.experiment == single.entry.reads.experiment == "SRX201001"
    assert sparse.entry.relation is AdoptionRelation.INSUFFICIENT_METADATA
    assert sparse.disposition is AdoptionDisposition.LOCAL
    converted = by_name["SRX201002_SRR101004.fastq.gz"]
    assert converted.entry.relation is AdoptionRelation.CONVERTED
    assert converted.disposition is AdoptionDisposition.LOCAL
    snapshot = engine.adopt(plan, policy=POLICY)
    assert not snapshot.bindings
    assert {item.path: item.content for item in snapshot.inputs} == {
        path: Content.from_bytes(value) for path, value in payloads.items()
    }


def test_fetchngs_2x_distinguishes_run_grouping_transform_and_mismatch(tmp_path):
    root, payloads, upstream = _inputs(tmp_path, "v2")
    engine = GenericAdoptionEngine(distributions=upstream)
    plan = engine.plan(AdoptionInput(root), policy=POLICY)
    assert plan.request.format is AdoptionFormat.FETCHNGS_2
    by_name = {Path(match.entry.path).name: match for match in plan.matches}
    expected = {
        "treated_1.fastq.gz": AdoptionRelation.RENAMED,
        "treated_2.fastq.gz": AdoptionRelation.RECOMPRESSED,
        "treated_5.fastq.gz": AdoptionRelation.UNDETERMINED,
        "ERX202003_ERR102006_1.fastq.gz": AdoptionRelation.CONVERTED,
        "ERX202003_ERR102006_2.fastq.gz": AdoptionRelation.CONVERTED,
        "ERX202003_ERR102006_3.fastq.gz": AdoptionRelation.CONVERTED,
        "unknown.fastq.gz": AdoptionRelation.INSUFFICIENT_METADATA,
    }
    assert {name: match.entry.relation for name, match in by_name.items()} == expected
    assert by_name["treated_1.fastq.gz"].entry.reads.geo_sample == "GSM200"
    assert by_name["treated_1.fastq.gz"].entry.reads.run == "ERR102001"
    assert by_name["treated_5.fastq.gz"].entry.reads.run == "ERR102005"
    assert by_name["ERX202003_ERR102006_3.fastq.gz"].entry.reads.role is ReadRole.TECHNICAL
    approved = engine.adopt(plan, policy=POLICY)
    assert {Path(item.path).name for item in approved.inputs if item.sources[0].provider == "ena"} == {"treated_1.fastq.gz"}
    assert {path: (root / path).read_bytes() for path in payloads} == payloads
    assert "pooled_label" not in json.dumps(approved.to_dict())
    assert str(root) not in json.dumps(approved.to_dict())


def test_fetchngs_historical_md5_by_itself_remains_local(tmp_path):
    root, _, _ = _inputs(tmp_path, "v1")
    engine = GenericAdoptionEngine()
    plan = engine.plan(AdoptionInput(root), policy=POLICY)
    first = next(match for match in plan.matches if match.entry.path.endswith("101001_1.fastq.gz"))
    assert first.entry.possible_sources
    assert first.entry.declared_checksums
    assert first.disposition is AdoptionDisposition.LOCAL
    assert first.source == Source("local")


def test_fetchngs_ambiguity_is_explicit_and_user_can_select_format(tmp_path):
    root, _, first = _inputs(tmp_path, "v1")
    version_two, _, second = _inputs(tmp_path, "v2")
    shutil.copytree(version_two / "ngs", root / "ngs")
    engine = GenericAdoptionEngine(distributions=(*first, *second))
    assert engine.probe(AdoptionInput(root)) == (AdoptionFormat.FETCHNGS_1, AdoptionFormat.FETCHNGS_2)
    with pytest.raises(OperationError) as ambiguous:
        engine.plan(AdoptionInput(root), policy=POLICY)
    assert ambiguous.value.diagnostic.code is ErrorCode.SOURCE_AMBIGUOUS
    selected = engine.plan(AdoptionInput(root, format=AdoptionFormat.FETCHNGS_1), policy=POLICY)
    assert all(match.entry.path.startswith("fastq/") for match in selected.matches)


def test_fetchngs_does_not_follow_metadata_symlinks(tmp_path):
    root, _, dists = _inputs(tmp_path, "v2")
    path = root / "ngs/samplesheet/samplesheet.csv"
    moving = tmp_path / "outside.csv"
    path.rename(moving)
    path.symlink_to(moving)
    with pytest.raises(OperationError) as bad:
        GenericAdoptionEngine(distributions=dists).plan(AdoptionInput(root), policy=POLICY)
    assert bad.value.diagnostic.code is ErrorCode.INVALID_PATH


def test_fetchngs_standalone_ngs_root(tmp_path):
    root, _, upstream = _inputs(tmp_path, "v2")
    engine = GenericAdoptionEngine(distributions=upstream)
    request = AdoptionInput(root / "ngs")
    assert engine.probe(request) == (AdoptionFormat.FETCHNGS_2,)
    match = next(match for match in engine.plan(request, policy=POLICY).matches if match.entry.path.endswith("treated_1.fastq.gz"))
    assert match.entry.path == "fastq/treated_1.fastq.gz"
    assert match.disposition is AdoptionDisposition.PUBLIC


def test_fetchngs_2x_fastqdl_merge_report_does_not_identify_a_public_member(tmp_path):
    root, payloads, upstream = _inputs(tmp_path, "v2-merge")
    engine = GenericAdoptionEngine(distributions=upstream)
    plan = engine.plan(AdoptionInput(root), policy=POLICY)
    match, = plan.matches
    assert match.entry.relation is AdoptionRelation.MERGED
    assert match.entry.path == "ngs/fastq/ERX202002.fastq.gz"
    assert match.entry.reads.experiment == "ERX202002"
    assert match.entry.reads.run is None
    assert match.disposition is AdoptionDisposition.LOCAL
    assert engine.adopt(plan, policy=POLICY).inputs[0].content == Content.from_bytes(payloads[match.entry.path])


@pytest.mark.parametrize(("method", "expected_member"), [
    ("ftp", "SRR500001_2.fastq.gz"),
    ("aspera", "SRR500001_1.fastq.gz"),
    (None, None),
    ("fastq-dl", None),
])
def test_fetchngs_transport_ordering_with_identical_content(tmp_path, method, expected_member):
    run = "SRR500001"
    members = tuple(f"{run}_{i}.fastq.gz" for i in (1, 2, 3))
    ftp_links = ";".join(f"ftp.sra.ebi.ac.uk/vol1/fastq/{run[:6]}/{run}/{name}" for name in members)
    aspera_links = ";".join(f"fasp.sra.ebi.ac.uk:/vol1/fastq/{run[:6]}/{run}/{name}" for name in members)
    raw = b"identical bytes for every upstream member"
    content = Content.from_bytes(raw)
    expected = f"{content.sha256}  {members[2]}"
    evidence = DistributionEvidence(content.size, (ChecksumEvidence("sha256", content.sha256, EvidenceBasis.CURRENT_UPSTREAM),))
    upstream = tuple(Distribution(Source("ena", run, "ena_fastq", member), evidence) for member in members)
    sheet = tmp_path / "samplesheet"
    sheet.mkdir()
    (sheet / "samplesheet.csv").write_text(
        "sample,fastq_1,fastq_2,run_accession,experiment_accession,library_layout,fastq_ftp,fastq_aspera\n"
        f"SRX500,{members[2]},mate.fastq.gz,{run},SRX500,PAIRED,{ftp_links},{aspera_links}\n"
    )
    fastq = tmp_path / "fastq"
    fastq.mkdir()
    (fastq / members[2]).write_bytes(raw)
    (fastq / "mate.fastq.gz").write_bytes(raw)
    # This checksum record cannot identify which archive member supplied bytes.
    (tmp_path / "original-checksum.txt").write_text(expected)
    if method:
        params = tmp_path / "pipeline_info"
        params.mkdir()
        (params / "params.json").write_text(json.dumps({"download_method": method}))
    plan = GenericAdoptionEngine(distributions=upstream).plan(AdoptionInput(tmp_path), policy=POLICY)
    match = next(item for item in plan.matches if item.entry.path.endswith(members[2]))
    if expected_member:
        assert match.disposition is AdoptionDisposition.PUBLIC and match.source.member == expected_member
    else:
        assert match.disposition is AdoptionDisposition.UNRESOLVED
        assert match.source is None


def test_fetchngs_fastqdl_single_run_group_is_a_rename_with_current_evidence(tmp_path):
    root, _, upstream = _inputs(tmp_path, "v2-merge")
    directory = root / "ngs"
    report = directory / "metadata/ERX202002-run-mergers.tsv"
    report.write_text("accession\tr1\tr2\nERX202002\tERR102003.fastq.gz\t\n")
    original, _ = upstream
    fastq = directory / "fastq/ERX202002.fastq.gz"
    joined = fastq.read_bytes()
    # The merge fixture contains two gzip members. fastq-dl restores a
    # single input group by moving rather than recompressing its bytes.
    fastq.write_bytes(joined[:original.evidence.size])
    (directory / "samplesheet/samplesheet.csv").unlink()
    engine = GenericAdoptionEngine(distributions=upstream)
    match, = engine.plan(AdoptionInput(root), policy=POLICY).matches
    assert match.entry.relation is AdoptionRelation.RENAMED
    assert match.entry.reads.run == "ERR102003"
    assert match.source.member == "ERR102003.fastq.gz"
