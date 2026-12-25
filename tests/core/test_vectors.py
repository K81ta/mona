"""Fixed identity fixtures with independent preimage verification."""

import gzip
import hashlib
import json
from dataclasses import replace
from pathlib import Path

import pytest

from mona.core.binding import Binding, Child
from mona.core.intent import Intent
from mona.core.models import Content, Selection, Source
from mona.core.snapshot import Citation, SnapshotMetadata, loads_snapshot

FIXTURE = Path(__file__).parents[1] / "fixtures" / "core" / "vectors-v1.json"
VECTORS = json.loads(FIXTURE.read_text(encoding="utf-8"))["cases"]
BY_NAME = {entry["name"]: entry for entry in VECTORS}


def _hash(domain, value):
    # Fixture preimages use ASCII object keys and exactly representable integers.
    # This independent JSON encoder suffices for that subset of JCS.
    serialized = json.dumps([domain, value], ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return f"{domain}:sha256:{hashlib.sha256(serialized.encode('utf-8')).hexdigest()}"


def _dataset_preimage(record):
    inputs = {entry["id"]: entry for entry in record["inputs"]}
    bindings = {entry["id"]: entry for entry in record["bindings"]}
    nonroots = {child["ref"] for entry in bindings.values() for child in entry["children"]}

    def compute(ref, role=None):
        if ref in inputs:
            item = inputs[ref]
            effective_role = item["role"] if role in {None, "member", "file"} else role
            return _hash("mona.dataset.leaf/1", ["sha256:" + item["content"]["sha256"], effective_role])
        item = bindings[ref]
        children = [[child["role"], compute(child["ref"], child["role"])] for child in item["children"]]
        if item["kind"] != "OrderedGroup":
            children.sort()
        return _hash("mona.dataset.binding/1", [item["kind"], item.get("sample_key"), children])

    return sorted(compute(ref) for ref in (inputs.keys() | bindings.keys()) - nonroots)


@pytest.mark.parametrize("vector", VECTORS, ids=lambda case: case["name"])
def test_at_53_fixed_snapshot_preimages_and_ids(vector):
    wire = vector["snapshot"]
    serialized = json.dumps(wire, ensure_ascii=False, indent=2)
    snapshot = loads_snapshot(serialized)
    assert snapshot.to_dict() == wire
    assert snapshot.snapshot_id == _hash("snapshot", {key: value for key, value in wire.items() if key != "snapshot_id"})
    assert snapshot.dataset_id == _hash("mona.dataset/1", _dataset_preimage(wire))
    assert snapshot.intent_fingerprint == _hash("intent", vector["intent"])
    assert snapshot.intent_fingerprint == Intent.from_dict(vector["intent"]).fingerprint
    request_digests = {_hash("request", record) for record in vector["intent"]["requests"]}
    assert {request.fingerprint for request in snapshot.requests} == request_digests
    for logical in snapshot.inputs:
        literal = bytes.fromhex(vector["bytes_hex"][logical.id])
        assert logical.content == Content.from_bytes(literal)
        assert logical.content.id == "sha256:" + hashlib.sha256(literal).hexdigest()


def _snapshot(name):
    return loads_snapshot(json.dumps(BY_NAME[name]["snapshot"]))


@pytest.mark.parametrize(
    ("left", "right", "same_dataset"),
    [
        ("single-content", "same-content-twice", False),
        ("single-content", "source-rebinding", True),
        ("single-content", "placement-change", True),
        ("single-content", "japanese-labels", True),
        ("single-content", "multiple-selections", True),
        ("ordered-group", "reversed-ordered-group", False),
        ("unordered-group", "unordered-group-disjoint-ids", True),
        ("paired-reads", "swapped-pair-assignment", False),
    ],
)
def test_at_03_expected_identity_changes_across_vectors(left, right, same_dataset):
    before, after = _snapshot(left), _snapshot(right)
    assert {item.content.id for item in before.inputs} == {item.content.id for item in after.inputs}
    assert (before.dataset_id == after.dataset_id) is same_dataset
    assert before.snapshot_id != after.snapshot_id


def test_at_03_whitespace_key_order_physical_move_and_release_are_invariant(tmp_path):
    wire = BY_NAME["single-content"]["snapshot"]
    snapshot = loads_snapshot(json.dumps(wire, indent=5, sort_keys=True))
    expected = bytes.fromhex(BY_NAME["single-content"]["bytes_hex"]["one"])
    path = tmp_path / "one"
    path.write_bytes(expected)
    moved = path.rename(tmp_path / "another")
    assert Content.from_bytes(moved.read_bytes()).id == snapshot.inputs[0].content.id
    moved.unlink()
    assert snapshot.to_dict() == wire
    assert snapshot.dataset_id == wire["dataset_id"]
    assert snapshot.snapshot_id == wire["snapshot_id"]


def test_at_03_alternate_sources_description_and_citation_change_only_snapshot_id():
    base = _snapshot("single-content")
    original = base.inputs[0]
    mirror = Source("url", url="https://mirror.example.com/public/a.txt")
    with_mirror = replace(base, inputs=(replace(original, sources=(*original.sources, mirror)),))
    described = replace(
        base, metadata=SnapshotMetadata(description="A public resource", citations=(Citation("An example"),)),
    )
    for changed in (with_mirror, described):
        assert changed.inputs[0].content.id == original.content.id
        assert changed.dataset_id == base.dataset_id
        assert changed.snapshot_id != base.snapshot_id


def test_at_03_logical_id_selection_rename_binding_structure_and_removal():
    base = _snapshot("single-content")
    original = base.inputs[0]
    changed_id = replace(base, inputs=(replace(original, id="renamed"),),
                         requests=(replace(base.requests[0], members=("renamed",)),))
    selected = _snapshot("multiple-selections")
    renamed = replace(selected, selections=(Selection("another", ("one",)), selected.selections[1]))
    for before, after in ((base, changed_id), (selected, renamed)):
        assert before.inputs[0].content.id == after.inputs[0].content.id
        assert before.dataset_id == after.dataset_id
        assert before.snapshot_id != after.snapshot_id

    bound = replace(base, bindings=(Binding("group", "GenericGroup", (Child("member", "one"),)),))
    assert bound.inputs[0].content.id == original.content.id
    assert bound.dataset_id != base.dataset_id
    assert bound.snapshot_id != base.snapshot_id

    many = _snapshot("unordered-group")
    surviving = next(item for item in many.inputs if item.id == "one")
    reduced = replace(many, inputs=(surviving,), bindings=(),
                      requests=tuple(replace(request, members=("one",)) for request in many.requests))
    assert reduced.inputs[0].content.id == surviving.content.id
    assert reduced.dataset_id != many.dataset_id
    assert reduced.snapshot_id != many.snapshot_id


def test_at_03_content_change_and_gzip_recompression_change_all_ids():
    base = _snapshot("single-content")
    original = base.inputs[0]
    gzip_a = gzip.compress(b"same uncompressed bytes", mtime=10)
    gzip_b = gzip.compress(b"same uncompressed bytes", mtime=11)
    assert gzip.decompress(gzip_a) == gzip.decompress(gzip_b)
    for a, b in [(b"before", b"after"), (gzip_a, gzip_b)]:
        before = replace(base, inputs=(replace(original, content=Content.from_bytes(a)),))
        after = replace(base, inputs=(replace(original, content=Content.from_bytes(b)),))
        assert before.inputs[0].content.id != after.inputs[0].content.id
        assert before.dataset_id != after.dataset_id
        assert before.snapshot_id != after.snapshot_id
