import json
from dataclasses import replace
from pathlib import Path

import pytest

from mona.contracts.diagnostics import Diagnostic, ErrorCode
from mona.contracts.sources import (
    Distribution,
    DistributionSet,
    ReadRole,
    RelationBasis,
    ResolutionStatus,
)
from mona.core.binding import Binding, Child
from mona.core.canonical import ValidationError
from mona.core.intent import Request
from mona.core.models import Content, LogicalInput, Source
from mona.sources.correspondence import (
    LibraryLayout,
    ReadConfiguration,
    SequencingReadRelation,
    read_correspondence,
)

_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "sources" / "correspondence" / "reads.json"


@pytest.fixture
def study():
    recorded = json.loads(_FIXTURE.read_text())
    request = Request(**recorded["request"])
    distributions = []
    logical = []
    for row in recorded["members"]:
        basis = RelationBasis(row["basis"])
        role = ReadRole(row["role"])
        origin = {
            "geo_series": request.accession, "geo_sample": "GSM201", "archive_sample": "ERS301",
            "experiment": "ERX401", "run": row["run"],
        }
        source = Source(row["provider"], row["run"], row["distribution"], row["member"], metadata={
            **origin, "biosample": "SAMEA501", "read_role": role.value, "read_role_basis": {
                RelationBasis.ARCHIVE_METADATA: "archive", RelationBasis.FILENAME_INFERENCE: "filename",
                RelationBasis.UNKNOWN: "unknown",
            }[basis],
        })
        relation = SequencingReadRelation(
            **origin, role=role, basis=basis, pair_key=row.get("pair_key"), library_layout=LibraryLayout(row["layout"]),
        )
        distributions.append(Distribution(source, suggested_path=f"upstream/{row['member']}", reads=relation))
        logical.append(LogicalInput(row["id"], f"renamed/{row['id']}.gz", (source,), Content.from_bytes(row["id"].encode())))
    result = DistributionSet(
        request.key, ResolutionStatus.PARTIAL, tuple(distributions),
        tuple(Diagnostic(ErrorCode.SOURCE_UNAVAILABLE, f"Run {run} is unavailable.", request_key=request.key)
              for run in recorded["failed_runs"]),
    )
    return request, result, tuple(logical)


def test_at26_library_layout_pairs_unpaired_technical_and_partial_study(study):
    request, resolution, inputs = study
    report = read_correspondence(resolution, request=request, inputs=inputs)
    assert (report.request_key, report.original_accession) == ("study", "GSE101")
    assert report.status == ResolutionStatus.PARTIAL
    assert report.diagnostics == resolution.diagnostics
    groups = {(group.run, group.distribution): group for group in report.groups}
    generated = groups["ERR11", "ena_fastq"]
    assert generated.configuration == ReadConfiguration.PAIRED_WITH_UNPAIRED
    assert generated.library_layout == LibraryLayout.PAIRED_END
    assert [member.relation.role for member in generated.members].count(ReadRole.TECHNICAL) == 2
    pair, = generated.pairs
    assert (pair.basis, pair.r1.logical_input.id, pair.r2.logical_input.id) == (
        RelationBasis.ARCHIVE_METADATA, "fastq-1", "fastq-2",
    )
    assert pair.r1.logical_input.content == Content.from_bytes(b"fastq-1")
    assert pair.r1.logical_input.path == "renamed/fastq-1.gz"
    assert pair.r1.suggested_path == "upstream/ERR11_1.fastq.gz"
    assert pair.r1.declared is None
    assert generated.unresolved == ()

    submitted = groups["ERR11", "submitted"]
    assert submitted.pairs[0].basis == RelationBasis.FILENAME_INFERENCE
    assert len(submitted.unresolved) == len(submitted.members) == 3
    assert next(member for member in submitted.members if member.source.member == "opaque-project-file.fq.gz").relation.role == ReadRole.UNKNOWN
    container = groups["ERR11", "sra"]
    assert container.configuration == ReadConfiguration.PAIRED_END
    assert len(container.members) == 1
    assert container.pairs == ()
    assert groups["ERR12", "ena_fastq"].configuration == ReadConfiguration.SINGLE_END
    assert groups["ERR12", "ena_fastq"].members[0].relation.archive_sample == generated.members[0].relation.archive_sample
    assert groups["ERR13", "ena_fastq"].pairs == ()
    assert len(groups["ERR13", "ena_fastq"].unresolved) == 1
    assert groups["ERR14", "submitted"].configuration == ReadConfiguration.UNKNOWN


def test_at26_explicit_sample_read_and_technical_bindings_keep_their_own_evidence(study):
    request, resolution, inputs = study
    bindings = (
        Binding("declared-pair", "Pair", (Child("R1", "submitted-beta"), Child("R2", "submitted-alpha"))),
        Binding("declared-single", "Unpaired", (Child("read", "single"),)),
        Binding("declared-technical", "TechnicalRead", (Child("index", "technical-a"), Child("technical", "technical-b"))),
        Binding("declared-run1", "Run", (Child("pair", "declared-pair"), Child("technical", "declared-technical"))),
        Binding("declared-run2", "Run", (Child("unpaired", "declared-single"),)),
        Binding("declared-sample", "Sample", (Child("run", "declared-run1"), Child("run", "declared-run2")),
                sample_key="lab-input-42", label="Label from researcher"),
    )
    inputs = tuple(replace(item, role="single") if item.id == "single" else item for item in inputs)
    report = read_correspondence(resolution, request=request, inputs=inputs, bindings=bindings)
    members = {member.logical_input.id: member for group in report.groups for member in group.members}
    renamed = members["submitted-alpha"]
    assert renamed.relation.role == ReadRole.R1
    assert renamed.relation.basis == RelationBasis.FILENAME_INFERENCE
    assert renamed.relation.geo_series == "GSE101" and renamed.relation.geo_sample == "GSM201"
    assert renamed.relation.experiment == "ERX401"
    assert renamed.source.metadata["biosample"] == "SAMEA501"
    assert renamed.declared.role == "R2"
    assert renamed.declared.basis is RelationBasis.USER_DECLARATION
    assert renamed.declared.sample_key == "lab-input-42"
    assert [binding.id for binding in renamed.declared.binding_path] == ["declared-sample", "declared-run1", "declared-pair"]
    assert members["single"].declared.role == "single"
    assert members["single"].declared.sample_key == "lab-input-42"
    assert members["technical-a"].declared.role == "index"
    assert members["technical-b"].declared.role == "technical"
    assert members["opaque-original"].declared is None


def test_at26_roles_survive_portable_source_roundtrip_without_guessing_pair(study):
    request, _, inputs = study
    inputs = tuple(LogicalInput.from_dict(item.to_dict()) for item in inputs)
    report = read_correspondence(request=request, inputs=inputs, request_members={"fastq-1", "fastq-2"})
    groups = report.groups
    assert report.status == ResolutionStatus.UNKNOWN
    assert len(groups) == 1
    group, = groups
    assert group.library_layout == LibraryLayout.UNKNOWN
    assert group.pairs == ()
    assert {member.relation.role for member in group.unresolved} == {ReadRole.R1, ReadRole.R2}
    assert all(member.relation.basis == RelationBasis.ARCHIVE_METADATA for member in group.members)


def test_at26_shared_content_cannot_select_a_logical_occurrence_by_archive_coordinate(study):
    request, resolution, inputs = study
    original = inputs[0]
    copy = replace(original, id="duplicate", path="separate/duplicate.gz")
    report = read_correspondence(resolution, request=request, inputs=(original, copy))
    group = next(group for group in report.groups if group.configuration is ReadConfiguration.PAIRED_WITH_UNPAIRED)
    pair, = group.pairs
    assert pair.r1.logical_input is None
    assert {member.logical_input.id for member in group.members if member.logical_input} == {"fastq-1", "duplicate"}
    assert report.diagnostics[-1].code is ErrorCode.SOURCE_AMBIGUOUS
    scoped = read_correspondence(resolution, request=request, inputs=(original, copy), request_members=("duplicate",))
    assert all(diagnostic.code is not ErrorCode.SOURCE_AMBIGUOUS for diagnostic in scoped.diagnostics)


def test_at26_duplicate_read_roles_and_conflicting_library_layout_leave_pair_unknown(study):
    request, resolution, _ = study
    first, second = resolution.distributions[:2]
    duplicate_role = replace(first, source=replace(first.source, member="another_R1.fq.gz"))
    result = replace(resolution, distributions=(first, second, duplicate_role))
    group, = read_correspondence(result, request=request).groups
    assert group.pairs == ()
    assert len(group.unresolved) == 3

    mismatched_layout = replace(second, reads=replace(second.reads, library_layout=LibraryLayout.SINGLE_END))
    result = replace(resolution, distributions=(first, mismatched_layout))
    group, = read_correspondence(result, request=request).groups
    assert group.library_layout == LibraryLayout.UNKNOWN
    assert group.configuration == ReadConfiguration.UNKNOWN
    assert group.pairs == ()
    assert len(group.unresolved) == 2


def test_at26_equal_source_coordinate_and_inferred_pair_keys_do_not_confirm_pairs(study):
    request, resolution, _ = study
    first, second = resolution.distributions[:2]
    same_source = replace(second, source=first.source)
    result = replace(resolution, distributions=(first, same_source))
    group, = read_correspondence(result, request=request).groups
    assert group.pairs == ()
    assert len(group.unresolved) == 2

    inferred_first = replace(first, reads=replace(first.reads, pair_basis=RelationBasis.FILENAME_INFERENCE))
    result = replace(resolution, distributions=(inferred_first, second))
    group, = read_correspondence(result, request=request).groups
    assert group.pairs[0].basis is RelationBasis.FILENAME_INFERENCE
    assert all(member.relation.basis is RelationBasis.ARCHIVE_METADATA for member in group.members)
    assert len(group.unresolved) == 2


def test_read_report_scope_and_local_explicit_bindings(study):
    request, resolution, _ = study
    item = LogicalInput("local", "some/local.fq", (Source("local"),))
    local = Binding("local-single", "Unpaired", (Child("read", item.id),))
    group, = read_correspondence(inputs=(item,), bindings=(local,)).groups
    member, = group.members
    assert member.relation.role == ReadRole.UNKNOWN
    assert member.declared.role == "read"
    with pytest.raises(ValidationError, match="unknown logical input"):
        read_correspondence(inputs=(item,), request_members=("missing",))
    with pytest.raises(ValidationError, match="keys differ"):
        read_correspondence(resolution, request=replace(request, key="wrong"))
