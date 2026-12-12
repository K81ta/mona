import json
from dataclasses import replace
from pathlib import Path

import pytest

from mona.core.binding import Binding, Child, project_bindings
from mona.core.canonical import ValidationError
from mona.core.models import LogicalInput, Selection, Source
from mona.sources.reference_set import (
    AssemblyStatus,
    bind_reference_set,
    compare_assemblies,
    reference_set,
)

_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "sources" / "correspondence" / "assemblies.json"


@pytest.fixture
def assembly_sources():
    recorded = json.loads(_FIXTURE.read_text())
    result = {}
    for name, record in recorded.items():
        provider = record.pop("provider")
        result[name] = Source(provider, f"fixture-{name}", "reference", f"{name}.fa.gz", metadata=record)
    return result


@pytest.mark.parametrize(("first", "second", "status"), [
    ("genome", "same_accession", AssemblyStatus.MATCH),
    ("genome", "other_version", AssemblyStatus.MISMATCH),
    ("genome", "other_accession", AssemblyStatus.MISMATCH),
    ("genome", "genbank_unknown", AssemblyStatus.UNKNOWN),
    ("genome", "missing_accession_version", AssemblyStatus.UNKNOWN),
    ("genome", "missing_label_patch", AssemblyStatus.UNKNOWN),
    ("genome", "same_label", AssemblyStatus.MATCH),
    ("genome", "other_patch_label", AssemblyStatus.MISMATCH),
    ("genome", "other_build_label", AssemblyStatus.MISMATCH),
    ("genome", "alias", AssemblyStatus.UNKNOWN),
    ("genome", "unknown", AssemblyStatus.UNKNOWN),
    ("cattle_1", "cattle_2", AssemblyStatus.MISMATCH),
])
def test_fr34_assembly_metadata_comparison(assembly_sources, first, second, status):
    assert compare_assemblies(assembly_sources[first], assembly_sources[second]) is status
    assert compare_assemblies(assembly_sources[second], assembly_sources[first]) is status


def test_fr34_explicit_reference_set_roles_are_distinct_from_selection(assembly_sources):
    genome = LogicalInput("genome", "reference/genome.fa", (assembly_sources["genome"],))
    gtf = LogicalInput("gtf", "reference/annotation.gtf", (assembly_sources["other_patch_label"],))
    auxiliary = LogicalInput("aux", "reference/known-ids.txt", (Source("local"),))
    inputs = (gtf, genome, auxiliary)
    binding = bind_reference_set("ref", (("genome", genome), ("annotation", gtf), ("auxiliary", auxiliary)),
                                 label="Declared reference resources")
    declared = reference_set(binding, inputs)
    selection = Selection("refs", tuple(item.id for item in inputs))
    selected = reference_set(selection, inputs)
    assert declared.association is binding and selected.association is selection
    assert {member.role for member in declared.members} == {"genome", "annotation", "auxiliary"}
    assert {member.role for member in selected.members} == {"file"}
    assert declared.status is selected.status is AssemblyStatus.MISMATCH
    mismatches = [comparison for comparison in declared.comparisons if comparison.status is AssemblyStatus.MISMATCH]
    assert len(mismatches) == 1
    assert {mismatches[0].first.id, mismatches[0].second.id} == {"genome", "gtf"}
    assert all(item.role == "file" for item in inputs)


def test_fr34_unknown_component_or_conflicting_multiple_sources(assembly_sources):
    genome = LogicalInput("genome", "reference/genome.fa", (assembly_sources["genome"],), role="genome")
    gtf = LogicalInput("gtf", "reference/annotation.gtf", (assembly_sources["same_label"],), role="annotation")
    auxiliary = LogicalInput("aux", "reference/known-ids.txt", (Source("local"),))
    members = (("genome", genome), ("annotation", gtf))
    binding = bind_reference_set("ref", members)
    assert reference_set(binding, (genome, gtf)).status is AssemblyStatus.MATCH
    binding_with_aux = bind_reference_set("ref", (*members, ("auxiliary", auxiliary)))
    assert reference_set(binding_with_aux, (genome, gtf, auxiliary)).status is AssemblyStatus.UNKNOWN
    both = replace(gtf, sources=(assembly_sources["same_label"], assembly_sources["other_patch_label"]))
    assert compare_assemblies(genome, both) is AssemblyStatus.UNKNOWN


def test_fr34_unscoped_version_names_and_invalid_accessions_are_inconclusive(assembly_sources):
    first = replace(assembly_sources["unknown"], metadata={"assembly": "v1.0", "assembly_accession": "GCF_1.1"})
    second = replace(first, metadata={"assembly": "v2.0", "assembly_accession": "GCF_1.2"})
    assert compare_assemblies(first, second) is AssemblyStatus.UNKNOWN


def test_fr34_explicit_projection_and_validation(assembly_sources):
    genome = LogicalInput("genome", "reference/genome.fa", (assembly_sources["genome"],), role="genome")
    gtf = LogicalInput("gtf", "reference/annotation.gtf", (assembly_sources["same_label"],), role="annotation")
    inputs = (genome, gtf)
    binding = bind_reference_set("ref", (("genome", genome), ("annotation", gtf)))
    projected, = project_bindings((binding,), inputs, {gtf.id})
    result = reference_set(projected, (gtf,))
    assert result.association.kind == "PartialReferenceSet"
    assert result.members[0].role == "annotation"
    assert result.status is AssemblyStatus.UNKNOWN
    with pytest.raises(ValidationError, match="unknown node or logical input"):
        reference_set(binding, (gtf,))
    with pytest.raises(ValidationError, match="requires a ReferenceSet"):
        reference_set(Binding("group", "GenericGroup", (Child("member", genome.id),)), inputs)
    with pytest.raises(ValidationError, match="conflicts with its binding role"):
        bind_reference_set("malformed", (("genome", genome), ("auxiliary", gtf)))
