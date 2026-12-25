import copy
import gzip
import json
from dataclasses import replace

import pytest

from mona.core.binding import Binding, Child
from mona.core.canonical import ValidationError, digest
from mona.core.models import Content, LogicalInput, Selection, Source
from mona.core.snapshot import (
    Citation,
    ImportedInput,
    ImportRecord,
    RequestResolution,
    Snapshot,
    SnapshotMetadata,
    dumps_snapshot,
    import_field_fingerprint,
    loads_snapshot,
    read_snapshot,
    write_snapshot,
)


def make_snapshot(inputs, **kwargs):
    return Snapshot(
        tuple(inputs),
        (RequestResolution("reads", digest("request", "reads"), tuple(item.id for item in inputs)),),
        digest("intent", "reads"),
        **kwargs,
    )


def local_input(identifier, content=None, *, path=None):
    return LogicalInput(identifier, path or f"data/{identifier}.fq", (Source("local"),), content)


def ena_source(member="example.fastq.gz"):
    return Source("ena", "ERR123456", "ena_fastq", member)


@pytest.fixture
def paired_snapshot():
    inputs = tuple(local_input(name, Content.from_bytes(name.encode())) for name in ("a", "b", "c", "d"))
    bindings = (
        Binding("pair-1", "Pair", (Child("R1", "a"), Child("R2", "b"))),
        Binding("pair-2", "Pair", (Child("R1", "c"), Child("R2", "d"))),
    )
    return make_snapshot(
        inputs, selections=(Selection("pilot", ("a", "b")),), bindings=bindings,
        metadata=SnapshotMetadata(title="試走"),
    )


def test_at04_json_spelling_and_set_order_are_identity_neutral(paired_snapshot):
    value = paired_snapshot.to_dict()
    for key in ("inputs", "requests", "selections", "bindings"):
        value[key].reverse()
    for item in value["requests"]:
        item["members"].reverse()
    for item in value["selections"]:
        item["members"].reverse()
    # Pair child roles carry meaning and the array order carries none for this type.
    for item in value["bindings"]:
        item["children"].reverse()
    wire = json.dumps(dict(reversed(list(value.items()))), ensure_ascii=True, separators=(",", ":"))
    opened = loads_snapshot(wire, expected_id=paired_snapshot.snapshot_id)
    assert opened == paired_snapshot
    assert dumps_snapshot(opened) == dumps_snapshot(paired_snapshot)


def test_at04_duplicate_keys_and_incompatible_ids_are_rejected(paired_snapshot):
    value = dumps_snapshot(paired_snapshot).decode()
    duplicate = value.replace('"sha256":', '"sha256": null, "sha256":', 1)
    assert duplicate != value
    with pytest.raises(ValidationError):
        loads_snapshot(duplicate)
    with pytest.raises(ValidationError, match="expected"):
        loads_snapshot(value, expected_id=digest("snapshot", "another expected definition"))
    with pytest.raises(ValidationError, match="snapshot ID mismatch"):
        loads_snapshot(value.replace(paired_snapshot.snapshot_id, digest("snapshot", "different")))
    with pytest.raises(ValidationError, match="dataset ID mismatch"):
        loads_snapshot(value.replace(paired_snapshot.dataset_id, digest("mona.dataset/1", "different")))


@pytest.mark.parametrize(
    "edit",
    [
        lambda value: value["requests"][0]["members"].append("unknown"),
        lambda value: value["inputs"][0]["content"].update(sha256="a" * 64),
        lambda value: value["inputs"].pop(),
        lambda value: value["selections"][0]["members"].append("d"),
        lambda value: value["bindings"][0]["children"][0].update(role="R3"),
        lambda value: value["inputs"][0].update(sources=[ena_source().to_dict()]),
        lambda value: value.update(unexpected_schema_field=1),
        lambda value: value.update(schema="mona.snapshot/2"),
        lambda value: value.update(canonicalization="future"),
        lambda value: value["inputs"][0].pop("content"),
        lambda value: value["inputs"][0].update(content=None),
        lambda value: value["inputs"].append(copy.deepcopy(value["inputs"][0])),
        lambda value: value["inputs"][0].update(path="/mnt/local/data"),
        lambda value: value["inputs"][0].update(path="x/../escape"),
        lambda value: value["inputs"][0].update(path=".mona/workspace"),
        lambda value: value["inputs"][0].update(path="data/B.FQ"),
        lambda value: value["inputs"][0].update(path="data"),
        lambda value: value.update(cache_root="/private/location"),
        lambda value: value["metadata"].update(retrieved_at="2000-01-01T00:00:00Z"),
        lambda value: value["metadata"].update(title=None),
        lambda value: value["metadata"].update(description="/home/example/private.data"),
        lambda value: value["inputs"][0].update(sources=[{
            "provider": "url", "url": "https://example.test/file?access_token=x"
        }]),
    ],
)
def test_at04_rejects_invalid_or_tampered_snapshot(paired_snapshot, edit):
    value = paired_snapshot.to_dict()
    edit(value)
    wire = json.dumps(value)
    with pytest.raises(ValidationError):
        loads_snapshot(wire)
    assert wire == json.dumps(value)


def test_unsafe_data_can_never_be_written(tmp_path):
    with pytest.raises(ValidationError, match="ancestor|overlapping"):
        make_snapshot((
            local_input("a", Content.from_bytes(b"a"), path="data/B"),
            local_input("b", Content.from_bytes(b"b"), path="DATA/b/file"),
        ))
    with pytest.raises(ValidationError, match="conflicting sizes"):
        first = Content.from_bytes(b"a")
        make_snapshot((
            local_input("a", first),
            local_input("b", replace(first, size=first.size + 1)),
        ))
    assert list(tmp_path.iterdir()) == []


def test_standalone_snapshot_write_requires_explicit_overwrite(tmp_path, paired_snapshot):
    path = tmp_path / "standalone.mona.json"
    write_snapshot(path, paired_snapshot)
    assert read_snapshot(path, expected_id=paired_snapshot.snapshot_id) == paired_snapshot
    original = path.read_bytes()
    with pytest.raises(FileExistsError):
        write_snapshot(path, replace(paired_snapshot, metadata=SnapshotMetadata(title="別データ定義")))
    assert path.read_bytes() == original


def test_at03_location_and_release_do_not_affect_ids(tmp_path, paired_snapshot):
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    paths = tuple(root / "inputs.mona.json" for root in (first, second))
    for path in paths:
        write_snapshot(path, paired_snapshot)
    local = first / paired_snapshot.inputs[0].path
    local.parent.mkdir()
    local.write_bytes(b"a")
    moved = second / "a.dat"
    local.rename(moved)
    moved.unlink()
    assert paths[0].read_bytes() == paths[1].read_bytes()
    assert read_snapshot(paths[0]).snapshot_id == paired_snapshot.snapshot_id


def _assert_snapshot_change(original, updated, *, dataset_change):
    assert original.snapshot_id != updated.snapshot_id
    assert (original.dataset_id != updated.dataset_id) == dataset_change


def test_at03_relative_placement_source_and_display_changes(paired_snapshot):
    first, *rest = paired_snapshot.inputs
    remote = ena_source()
    for replacement in (
        replace(first, path="elsewhere/a.fq"),
        replace(first, sources=(remote,)),
        replace(first, sources=(remote, *first.sources)),
    ):
        assert replacement.content.id == first.content.id
        _assert_snapshot_change(paired_snapshot, replace(paired_snapshot, inputs=(replacement, *rest)), dataset_change=False)
    for metadata in (
        replace(paired_snapshot.metadata, title="メチル化"),
        SnapshotMetadata(description="Description of archived reads"),
        SnapshotMetadata(citations=(Citation("Example article", doi="10.1000/example"),)),
    ):
        _assert_snapshot_change(paired_snapshot, replace(paired_snapshot, metadata=metadata), dataset_change=False)


def test_at03_id_only_and_selection_changes(paired_snapshot):
    first, *rest = paired_snapshot.inputs
    label = "renamed"
    renamed = make_snapshot(
        (replace(first, id=label), *rest),
        selections=(Selection("pilot", (label, "b")),),
        bindings=(replace(paired_snapshot.bindings[0], children=(Child("R1", label), Child("R2", "b"))),
                  paired_snapshot.bindings[1]),
        metadata=paired_snapshot.metadata,
    )
    for updated in (
        renamed,
        replace(paired_snapshot, selections=(*paired_snapshot.selections, Selection("validation", ("a",)))),
        replace(paired_snapshot, selections=(Selection("retitled", ("a", "b")),)),
    ):
        _assert_snapshot_change(paired_snapshot, updated, dataset_change=False)


def test_at03_pairing_exclusion_duplicate_content_and_update(paired_snapshot):
    inputs = paired_snapshot.inputs
    re_paired = (
        Binding("pair-1", "Pair", (Child("R1", "a"), Child("R2", "d"))),
        Binding("pair-2", "Pair", (Child("R1", "c"), Child("R2", "b"))),
    )
    original_bytes = tuple(item.content.id for item in inputs)
    _assert_snapshot_change(paired_snapshot, replace(paired_snapshot, bindings=re_paired), dataset_change=True)
    reduced = make_snapshot(inputs[:2], bindings=paired_snapshot.bindings[:1])
    _assert_snapshot_change(paired_snapshot, reduced, dataset_change=True)
    assert tuple(item.content.id for item in reduced.inputs) == original_bytes[:2]
    repeated = make_snapshot((*inputs, local_input("e", inputs[0].content)), bindings=paired_snapshot.bindings)
    _assert_snapshot_change(paired_snapshot, repeated, dataset_change=True)
    assert repeated.inputs[-1].content.id == inputs[0].content.id
    updated = replace(paired_snapshot, inputs=(replace(inputs[0], content=Content.from_bytes(b"new")), *inputs[1:]))
    _assert_snapshot_change(paired_snapshot, updated, dataset_change=True)
    assert updated.inputs[0].content.id != inputs[0].content.id


def test_at03_recompression_changes_all_content_identities():
    common = b"@read\nCAAA\n+\nIIII\n"
    first = gzip.compress(common, mtime=0)
    second = gzip.compress(common, mtime=1)
    assert gzip.decompress(first) == gzip.decompress(second)
    a, b = (Content.from_bytes(item) for item in (first, second))
    assert a.id != b.id
    s1, s2 = (make_snapshot((local_input("reads", item),)) for item in (a, b))
    _assert_snapshot_change(s1, s2, dataset_change=True)


def test_import_baseline_is_scoped_and_part_of_snapshot_identity(paired_snapshot):
    source = digest("snapshot", "origin")
    base = ImportedInput("original", "a", {"path": import_field_fingerprint("path", "original-path")})
    provenance = ImportRecord(source, (base,), "https://example.test/repository", "a" * 40)
    updated = replace(paired_snapshot, imports=(provenance,))
    assert loads_snapshot(dumps_snapshot(updated)) == updated
    _assert_snapshot_change(paired_snapshot, updated, dataset_change=False)
    with pytest.raises(ValidationError, match="unknown input"):
        replace(updated, imports=(replace(provenance, members=(replace(base, target_input_id="unknown"),)),))
    with pytest.raises(ValidationError, match="multiple import bases"):
        replace(updated, imports=(provenance, replace(provenance, commit="b" * 40)))
    with pytest.raises(ValidationError, match="unknown import"):
        ImportedInput("original", "a", {"private_home": digest("import-base", "/secret")})
