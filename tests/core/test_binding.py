from dataclasses import replace

import pytest

from mona.core.binding import (
    Binding,
    Child,
    compile_forest,
    project_bindings,
    validate_forest,
)
from mona.core.canonical import ValidationError
from mona.core.identity import dataset_id
from mona.core.models import Content, LogicalInput, Source


def leaf(name: str, role: str = "file") -> LogicalInput:
    return LogicalInput(name, f"data/{name}", (Source("local"),), Content.from_bytes(name.encode()), role)


def pair(name: str = "pair", a: str = "a", b: str = "b") -> Binding:
    return Binding(name, "Pair", (Child("R1", a), Child("R2", b)))


def group(name: str, *members: str) -> Binding:
    return Binding(name, "GenericGroup", tuple(Child("member", member) for member in members))


@pytest.mark.parametrize("bindings,expected", [
    ((group("left", "right"), group("right", "left")), "Cycle"),
    ((group("left", "left"),), "itself"),
    ((group("left", "a"), group("right", "a")), "more than one"),
    ((group("left", "a", "a"),), "more than one"),
    ((group("left", "child"), group("right", "child"), group("child", "a")), "more than one"),
    ((group("left", "absent"),), "unknown"),
    ((group("a", "b"),), "Duplicate"),
    ((group("left", "a"), group("left", "b")), "Duplicate"),
    ((Binding("s", "Sample", (Child("run", "a"),)),), "kind"),
    ((pair(),), "conflicts"),
])
def test_invalid_forest(bindings, expected):
    with pytest.raises(ValidationError, match=expected):
        validate_forest(bindings, (leaf("a", "R2"), leaf("b")))


@pytest.mark.parametrize("record", [
    {"id": "p", "kind": "Pair", "children": [{"role": "R1", "ref": "a"}]},
    {"id": "p", "kind": "Pair", "children": [{"role": "R2", "ref": "a"}, {"role": "R2", "ref": "b"}]},
    {"id": "p", "kind": "Pair", "children": [{"role": "unknown", "ref": "a"}]},
    {"id": "p", "kind": "ReferenceSet", "children": [{"role": "annotation", "ref": "a"}]},
    {"id": "p", "kind": "TechnicalRead", "children": []},
    {"id": "p", "kind": "other", "children": [{"role": "member", "ref": "a"}]},
    {"id": "p", "kind": "OrderedGroup", "children": [{"role": "member", "ref": "a"}], "semantic": True},
    {"id": "p", "kind": "OrderedGroup", "children": [{"role": "member", "ref": "a"}], "sample_key": "A"},
    {"id": "p", "kind": "OrderedGroup", "children": [{"role": "member", "ref": "a"}], "label": None},
    {"id": "p", "kind": "OrderedGroup", "children": [{"role": "member", "ref": "request:r"}]},
])
def test_binding_wire_validates_attributes_roles_and_children(record):
    with pytest.raises(ValidationError):
        Binding.from_dict(record)


def test_run_supports_pairs_single_end_technical_unknown_and_multiple_distributions():
    tech = Binding("t", "TechnicalRead", (Child("technical", "d"), Child("index", "e"), Child("index", "f")))
    single = Binding("s", "Unpaired", (Child("read", "c"),))
    second_pair = pair("p2", "g", "h")
    run = Binding("r", "Run", (
        Child("pair", "pair"), Child("pair", "p2"), Child("unpaired", "s"), Child("technical", "t"),
        Child("file", "i"),
    ), label="archive display")
    sample = Binding("sample", "Sample", (Child("run", "r"),), sample_key="sample-A", label="試料A")
    inputs = tuple(leaf(name, role) for name, role in [
        ("a", "R1"), ("b", "R2"), ("c", "single"), ("d", "technical"), ("e", "index"),
        ("f", "index"), ("g", "R1"), ("h", "R2"), ("i", "unknown"), ("j", "file"),
    ])
    bindings = (sample, second_pair, tech, single, pair(), run)
    forest = compile_forest(bindings, inputs)
    assert set(forest.roots) == {"sample", "j"}
    assert forest.postorder[-1] == sample
    assert Binding.from_dict(sample.to_dict()) == sample
    assert Binding.from_dict(run.to_dict()) == run
    assert dataset_id(inputs, bindings).startswith("mona.dataset/1:sha256:")


def test_explicit_partial_projection_preserves_role_and_both_full_and_unavailable_cases():
    a, b, genome, annotation = (leaf(name) for name in ("a", "b", "fasta", "gtf"))
    bindings = (
        pair(),
        Binding("reference", "ReferenceSet", (Child("genome", genome.id), Child("annotation", annotation.id))),
        Binding("run", "Run", (Child("pair", "pair"),)),
        Binding("sample", "Sample", (Child("run", "run"),), sample_key="X"),
    )
    projected = project_bindings(bindings, (a, b, genome, annotation), {a.id, annotation.id})
    by_kind = {item.kind: item for item in projected}
    assert by_kind["PartialPair"].children == (Child("R1", a.id),)
    assert by_kind["PartialReferenceSet"].children == (Child("annotation", annotation.id),)
    assert by_kind["Sample"].sample_key == "X"
    assert by_kind["Run"].children == (Child("pair", "pair"),)
    assert dataset_id((a, annotation), projected) != dataset_id((a, annotation))
    assert dataset_id((a, b, genome, annotation), bindings) == dataset_id(
        (a, b, genome, annotation), project_bindings(bindings, (a, b, genome, annotation), {a.id, b.id, genome.id, annotation.id})
    )
    with pytest.raises(ValidationError, match="fixed content"):
        dataset_id((a, replace(b, content=None), genome, annotation), bindings)
    with pytest.raises(ValidationError, match="unknown"):
        dataset_id((a, genome, annotation), bindings)
    with pytest.raises(ValidationError, match="unknown"):
        project_bindings(bindings, (a, b, genome, annotation), {"missing"})


def test_ordered_projection_keeps_the_remaining_order():
    inputs = tuple(leaf(name) for name in ("a", "b", "c"))
    ordered = Binding("order", "OrderedGroup", tuple(Child("member", name) for name in ("c", "b", "a")))
    projected, = project_bindings((ordered,), inputs, {"a", "c"})
    assert projected.children == (Child("member", "c"), Child("member", "a"))
