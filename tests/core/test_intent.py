import re
from dataclasses import replace

import pytest

from mona.core.canonical import ValidationError
from mona.core.intent import (
    Intent,
    IntentBinding,
    IntentChild,
    IntentSelection,
    Request,
    dumps_intent,
    loads_intent,
    read_intent,
    write_intent,
)
from mona.core.models import Content, LogicalInput, Source

MANIFEST = """\
# Study notes
schema = "mona.intent/1"

[[requests]]
key = "reads"
provider = "ena"
accession = "PRJEB123"  # Study accession
distribution = "ena_fastq"
runs = ["ERR2", "ERR1"]
members = ["b.fastq.gz", "a.fastq.gz"]
placement = "data"

[[requests]]
key = 'reference' # Local reference
provider='local'
path = 'genome.fa'

[[selections]]
name = "pilot"
members = ["request:reads", "request:reference"]

[[bindings]]
id = "analysis"
kind = "OrderedGroup"
children = [
    {role = "member", ref = "request:reads#a.fastq.gz"},
    {role = "member", ref = "request:reference"},
]
"""


def test_at_01_toml_format_and_irrelevant_order_do_not_change_fingerprints():
    original = loads_intent(MANIFEST)
    swapped = """\
  schema = 'mona.intent/1' # another comment
  [[requests]]
  provider = 'local'
  path = "genome.fa"
  key = 'reference'
  [[requests]]
  members = [ 'a.fastq.gz', 'b.fastq.gz' ]
  key = 'reads'
  provider = 'ena'
  accession = 'PRJEB123'
  distribution = 'ena_fastq'
  runs = ['ERR1', 'ERR2']
  placement = 'data'
  [[selections]]
  members = ['request:reference', 'request:reads']
  name = 'pilot'
  [[bindings]]
  kind = 'OrderedGroup'
  id = 'analysis'
  children = [
      {ref = 'request:reads#a.fastq.gz', role = 'member'},
      {ref = 'request:reference', role = 'member'},
  ]
"""
    reordered = loads_intent(swapped.encode())
    assert original.fingerprint == reordered.fingerprint
    assert {req.key: req.fingerprint for req in original.requests} == {
        req.key: req.fingerprint for req in reordered.requests
    }
    changes = original.changes_from(reordered)
    assert not (changes.added or changes.removed or changes.modified)
    assert not changes.selections_changed
    assert not changes.bindings_changed
    assert dumps_intent(original) == MANIFEST
    assert dumps_intent(reordered) == swapped


@pytest.mark.parametrize(
    ("field_name", "value", "classification"),
    [
        ("accession", "PRJEB456", "source_changed"),
        ("release", "47", "source_changed"),
        ("distribution", "submitted", "source_changed"),
        ("members", ("a.fastq.gz",), "selector_changed"),
        ("include", ("*.fastq.gz",), "selector_changed"),
        ("exclude", ("*technical*",), "selector_changed"),
        ("runs", ("ERR3",), "selector_changed"),
        ("placement", "new/data", "placement_changed"),
    ],
)
def test_at_01_classifies_semantic_differences_per_request(field_name, value, classification):
    original = loads_intent(MANIFEST)
    changed = original.with_request(replace(original.requests[0], **{field_name: value}))
    assert changed.fingerprint != original.fingerprint
    assert changed.requests[0].fingerprint != original.requests[0].fingerprint
    assert changed.requests[1].fingerprint == original.requests[1].fingerprint
    (delta,) = changed.changes_from(original).modified
    assert delta.key == "reads"
    assert delta.fields == (field_name,)
    assert getattr(delta, classification)
    assert loads_intent(dumps_intent(changed)).to_dict() == changed.to_dict()


def test_at_01_classifies_single_file_checksum_constraints():
    original = loads_intent(MANIFEST)
    changed = original.with_request(replace(original.requests[1], expected_checksums={"sha256": "c" * 64}))
    (delta,) = changed.changes_from(original).modified
    assert delta.key == "reference"
    assert delta.fields == ("expected_checksums",)
    assert delta.constraints_changed
    assert changed.requests[0].fingerprint == original.requests[0].fingerprint


def test_at_01_global_relationship_differences_and_pending_exclusion():
    original = loads_intent(MANIFEST)
    changed_selection = original.with_selection(IntentSelection("pilot", ("request:reads",)))
    reversed_binding = replace(original.bindings[0], children=original.bindings[0].children[::-1])
    changed_binding = original.with_binding(reversed_binding)
    assert changed_selection.fingerprint != original.fingerprint
    assert changed_selection.changes_from(original).selections_changed
    assert not changed_selection.changes_from(original).modified
    assert changed_binding.fingerprint != original.fingerprint
    assert changed_binding.changes_from(original).bindings_changed
    assert not changed_binding.changes_from(original).modified
    marker = f"pending:sha256:{'a' * 64}"
    record = f"pending-record:sha256:{'b' * 64}"
    pending = original.with_pending(marker, record)
    assert pending.fingerprint == original.fingerprint
    assert pending.changes_from(original) == original.changes_from(original)
    persisted = loads_intent(dumps_intent(pending))
    assert (persisted.pending_id, persisted.pending_record_id) == (marker, record)
    cleared = loads_intent(dumps_intent(pending.with_pending(None, None)))
    assert (cleared.pending_id, cleared.pending_record_id) == (None, None)
    with pytest.raises(ValidationError, match="must be present together"):
        original.with_pending(marker, None)


def test_toml_edits_preserve_unrelated_comments_and_report_removal_atomically(tmp_path):
    original = loads_intent(MANIFEST)
    changed = original.with_request(replace(original.requests[0], accession="PRJEB456"))
    serialized = dumps_intent(changed)
    assert '# Study notes' in serialized
    assert 'accession = "PRJEB456"  # Study accession' in serialized
    assert "key = 'reference' # Local reference\nprovider='local'\npath = 'genome.fa'" in serialized
    path = tmp_path / "mona.toml"
    write_intent(path, original)
    with pytest.raises(FileExistsError):
        write_intent(path, changed)
    assert path.read_text() == MANIFEST
    with pytest.raises(ValidationError, match="Unknown identifier"):
        original.without_requests(("reads", "unknown"))
    assert dumps_intent(original) == MANIFEST
    write_intent(path, changed, overwrite=True)
    assert read_intent(path).fingerprint == changed.fingerprint


def test_removing_an_entry_preserves_unrelated_comments_and_keys():
    original = loads_intent(MANIFEST).with_request(Request("unused", "local", path="data/unused"))
    changed = original.without_requests(("unused",))
    assert changed.changes_from(original).removed == ("unused",)
    assert '# Local reference' in dumps_intent(changed)
    assert loads_intent(dumps_intent(changed)).to_dict() == changed.to_dict()


def test_original_inline_representation_is_editable():
    original = loads_intent('schema="mona.intent/1"\nrequests=[] # requests\n')
    changed = original.with_request(Request("new", "local", path="local/file"))
    serialized = dumps_intent(changed)
    assert 'requests=[{' in serialized
    assert '# requests' in serialized
    assert loads_intent(serialized).requests == changed.requests


def test_unchanged_checksum_comments_survive_editing_a_different_checksum():
    document = f"""\
schema = "mona.intent/1"
[[requests]]
key = "data"
provider = "local"
path = "data.txt"
[requests.expected_checksums]
md5 = "{'b' * 32}"  # Source checksum
sha256 = "{'a' * 64}"
"""
    original = loads_intent(document)
    check = {"sha256": "c" * 64, "md5": "b" * 32}
    changed = original.with_request(replace(original.requests[0], expected_checksums=check))
    assert f'md5 = "{check["md5"]}"  # Source checksum' in dumps_intent(changed)
    assert loads_intent(dumps_intent(changed)).requests[0].expected_checksums == check


@pytest.mark.parametrize(
    "document",
    [
        "version = 6\ninput = []",
        "schema = 'mona.intent/2'",
        "schema = 'mona.intent/1'\nschema = 'mona.intent/1'",
        "schema = 'mona.intent/1'\nlegacy = true",
        "schema = 'mona.intent/1'\npending_id = 'inputs.mona.json'",
        f"schema = 'mona.intent/1'\npending_id = 'pending:sha256:{'a' * 64}'",
        f"schema = 'mona.intent/1'\npending_record_id = 'pending-record:sha256:{'b' * 64}'",
        "schema = 'mona.intent/1'\nrequests = 2",
        "schema = 'mona.intent/1'\n[[requests]]\nkey = 'foo'\nprovider = 'local'\npath = '../file'",
        "schema = 'mona.intent/1'\n[[requests]]\nkey = 'foo'\nprovider = 'local'\npath = '/home/x'",
        "schema = 'mona.intent/1'\n[[requests]]\nkey = 'foo'\nprovider = 'url'\nurl = 'https://example.com/data?sig=private'",
    ],
)
def test_intent_rejects_unknown_fields_invalid_sources_and_old_formats(document):
    with pytest.raises(ValidationError):
        loads_intent(document)


def test_checksummed_local_and_snapshot_selectors_roundtrip():
    local = Request("retained", "local", path="samples/retained.fastq.gz", expected_checksums={"md5": "A" * 32})
    imported = Request(
        "upstream", "snapshot", url="https://github.example.com/lab/study", git_ref="v2",
        git_path="definitions/inputs.mona.json", snapshot_selections=("pilot",),
        snapshot_id=f"snapshot:sha256:{'a' * 64}", placement="inputs",
    )
    assert local.expected_checksums == {"md5": "a" * 32}
    assert re.fullmatch(r"request:sha256:[0-9a-f]{64}", imported.fingerprint)
    original = Intent((local, imported))
    assert loads_intent(dumps_intent(original)).to_dict() == original.to_dict()
    changed = original.with_request(replace(imported, snapshot_selections=("publication",)))
    (delta,) = changed.changes_from(original).modified
    assert delta.selector_changed and not delta.source_changed


def test_intent_expands_selection_request_refs_and_rejects_binding_ambiguity():
    reads = Request("reads", "ena", accession="PRJEB123", distribution="ena_fastq")
    first = LogicalInput(
        "one", "reads/r1.fq", (Source("ena", "ERR1", "ena_fastq", "r1.fq"),), Content.from_bytes(b"A"),
    )
    second = LogicalInput(
        "two", "reads/r2.fq", (Source("ena", "ERR1", "ena_fastq", "r2.fq"),), Content.from_bytes(b"B"),
    )
    exact = IntentBinding(
        "pair", "Pair", (IntentChild("R1", "request:reads#r1.fq"), IntentChild("R2", "request:reads#r2.fq")),
    )
    intent = Intent(
        (reads,), (IntentSelection("both", ("request:reads",)), IntentSelection("first", ("one",))), (exact,),
    )
    selections, bindings = intent.resolve_relationships({"reads": (second, first)})
    assert [(sel.name, sel.members) for sel in selections] == [("both", ("one", "two")), ("first", ("one",))]
    assert {(child.role, child.ref) for child in bindings[0].children} == {("R1", "one"), ("R2", "two")}
    ambiguous = replace(exact, children=(IntentChild("R1", "request:reads"), exact.children[1]))
    with pytest.raises(ValidationError, match="more than one"):
        intent.with_binding(ambiguous).resolve_relationships({"reads": (first, second)})
    with pytest.raises(ValidationError, match="No resolved input"):
        intent.resolve_relationships({"reads": (first,)})
