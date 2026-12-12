from dataclasses import replace
from gzip import compress

import pytest

from mona.core.binding import Binding, Child
from mona.core.canonical import ValidationError
from mona.core.identity import dataset_id
from mona.core.models import (
    Content,
    LogicalInput,
    Selection,
    Source,
    validate_selections,
)


def inputs(*names: str) -> tuple[LogicalInput, ...]:
    return tuple(
        LogicalInput(name, f"files/{name}", (Source("local"),), Content.from_bytes(name.encode()))
        for name in names
    )


def pair(name: str, a: str, b: str) -> Binding:
    return Binding(name, "Pair", (Child("R1", a), Child("R2", b)))


def test_dataset_assigns_different_ids_to_pairings_with_identical_content_set():
    a, b, c, d = inputs("A", "B", "C", "D")
    original = dataset_id((a, b, c, d), (pair("pair1", a.id, b.id), pair("pair2", c.id, d.id)))
    switched = dataset_id((a, b, c, d), (pair("pair1", a.id, d.id), pair("pair2", c.id, b.id)))
    switched_roles = dataset_id((a, b, c, d), (pair("pair1", b.id, a.id), pair("pair2", c.id, d.id)))
    assert len({original, switched, switched_roles}) == 3


def test_dataset_ignores_internal_ids_source_label_path_and_history():
    a, b = inputs("A", "B")
    original_bindings = (
        pair("p", a.id, b.id),
        Binding("run", "Run", (Child("pair", "p"),), label="lane 1"),
        Binding("sample", "Sample", (Child("run", "run"),), sample_key="S", label="試料"),
    )
    remote_a = Source("ena", "SRR10", "fastq", "split-1.fq")
    remote_b = Source("ena", "SRR10", "fastq", "split-2.fq")
    switched_inputs = (replace(a, path="reads/split-1.fq", sources=(remote_a,)), replace(b, sources=(remote_b,)))
    renamed_a, renamed_b = (replace(item, id=f"renamed-{item.id}") for item in switched_inputs)
    renamed_bindings = (
        pair("p-new", renamed_a.id, renamed_b.id),
        Binding("second-run", "Run", (Child("pair", "p-new"),)),
        Binding("second-sample", "Sample", (Child("run", "second-run"),), sample_key="S", label="different display"),
    )
    assert dataset_id((a, b), original_bindings) == dataset_id(switched_inputs, original_bindings)
    assert dataset_id((renamed_b, renamed_a), reversed(renamed_bindings)) == dataset_id((a, b), original_bindings)
    changed_key = (*renamed_bindings[:-1], replace(renamed_bindings[-1], sample_key="different-key"))
    assert dataset_id((renamed_a, renamed_b), changed_key) != dataset_id((a, b), original_bindings)


def test_reference_revision_matches_a_fresh_registration_of_same_content():
    genome, annotation = inputs("genome", "annotation")
    original = Content.from_bytes(b"release 46")
    revision = Content.from_bytes(b"release 47")
    release_46 = replace(annotation, content=original, sources=(Source("gencode", "46", "gtf", "v46.gtf"),))
    release_47 = replace(release_46, content=revision, sources=(Source("gencode", "47", "gtf", "v47.gtf"),))
    fresh = replace(release_47, id="new-annotation", path="new/annotation")
    ref = Binding("ref", "ReferenceSet", (Child("genome", genome.id), Child("annotation", annotation.id)))
    fresh_ref = Binding("fresh-ref", "ReferenceSet", (Child("annotation", fresh.id), Child("genome", genome.id)))
    assert dataset_id((genome, release_46), (ref,)) != dataset_id((genome, release_47), (ref,))
    assert dataset_id((genome, release_47), (ref,)) == dataset_id((fresh, genome), (fresh_ref,))


def test_dataset_handles_selection_multimembership_without_changing_occurrence_count():
    a, b = inputs("A", "B")
    initial = dataset_id((a, b))
    pilot = Selection("pilot", (a.id,))
    renamed = replace(pilot, name="discovery")
    full = Selection("full", (a.id, b.id))
    for selections in ((pilot,), (renamed,), (pilot, full)):
        validate_selections(selections, (a, b))
        assert dataset_id((a, b)) == initial
    second_a = replace(a, id="independent-A", path="different/a")
    assert dataset_id((a, b, second_a)) != initial
    assert dataset_id((second_a, a, b)) == dataset_id((a, b, second_a))
    assert dataset_id((a,)) != dataset_id((a, second_a))


def test_structural_multiplicity_and_order_rules():
    a, b, c = inputs("A", "B", "C")
    c = replace(c, content=b.content)
    children = (Child("member", a.id), Child("member", b.id), Child("member", c.id))
    unordered = Binding("unordered", "GenericGroup", children)
    reverse_unordered = replace(unordered, children=children[::-1])
    ordered = Binding("ordered", "OrderedGroup", children)
    reverse_ordered = replace(ordered, children=children[::-1])
    assert dataset_id((a, b, c), (unordered,)) == dataset_id((b, c, a), (reverse_unordered,))
    assert dataset_id((a, b, c), (ordered,)) != dataset_id((c, b, a), (reverse_ordered,))
    assert dataset_id((a, b, c), (ordered,)) != dataset_id((a, b, c), (unordered,))
    assert dataset_id((a, b, c), (unordered,)) != dataset_id((a, b), (replace(unordered, children=children[:2]),))


def test_leaf_role_is_semantic_and_agrees_with_explicit_binding_role():
    a, b = inputs("A", "B")
    assigned = replace(a, role="R1")
    assert dataset_id((a, b)) != dataset_id((assigned, b))
    relationship = (pair("pair", a.id, b.id),)
    assert dataset_id((a, b), relationship) == dataset_id((assigned, b), relationship)
    with pytest.raises(ValidationError, match="conflicts"):
        dataset_id((replace(a, role="R2"), b), relationship)


def test_unpaired_binding_preserves_explicit_single_end_and_unpaired_roles():
    a, = inputs("A")
    relationship = (Binding("reads", "Unpaired", (Child("read", a.id),)),)
    identifiers = {
        role: dataset_id((replace(a, role=role),), relationship)
        for role in ("file", "read", "single", "unpaired")
    }
    assert identifiers["file"] == identifiers["read"]
    assert len({identifiers[role] for role in ("read", "single", "unpaired")}) == 3


def test_gzip_content_hash_uses_distributed_bytes_and_does_not_decompress():
    a, = inputs("A")
    first = replace(a, content=Content.from_bytes(compress(b"the same uncompressed text", mtime=0)))
    second = replace(a, content=Content.from_bytes(compress(b"the same uncompressed text", mtime=1)))
    assert first.content.id != second.content.id
    assert dataset_id((first,)) != dataset_id((second,))


def test_very_deep_forest_has_no_recursion_dependency():
    a, = inputs("A")
    bindings = tuple(
        Binding(f"g{index}", "GenericGroup", (Child("member", a.id if index == 0 else f"g{index - 1}"),))
        for index in range(2_000)
    )
    assert dataset_id((a,), bindings) == dataset_id((a,), reversed(bindings))
    assert dataset_id((a,), bindings) != dataset_id((a,), bindings[:-1])


def test_dataset_rejects_conflicting_size_for_content_identifier():
    a, b = inputs("A", "B")
    broken = Content(a.content.sha256, a.content.size + 1)
    with pytest.raises(ValidationError, match="Conflicting sizes"):
        dataset_id((a, replace(b, content=broken)))
