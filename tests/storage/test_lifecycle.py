"""Selection, Intent, layout and Content changes are independent."""

from dataclasses import replace

import pytest

from mona.contracts.common import ProjectFiles
from mona.contracts.diagnostics import OperationError
from mona.contracts.storage import ProjectMutation
from mona.core.canonical import ValidationError
from mona.core.intent import IntentSelection, Request, loads_intent
from mona.core.models import Content, LogicalInput, Source
from mona.core.snapshot import RequestResolution, Snapshot, write_snapshot
from mona.storage.journal import ProjectJournal
from mona.storage.lifecycle import (
    adopt_content,
    change_placement,
    delete_selections,
    exclude_members,
    remove_requests,
)


def test_intent_batch_removal_preserves_snapshot_data_and_comments(tmp_path):
    files = ProjectFiles(tmp_path)
    definition = tmp_path / files.intent
    definition.write_text(
        'schema = "mona.intent/1"\n\n'
        '# first\n[[requests]]\nkey = "a"\nprovider = "local"\npath = "data/a"\n\n'
        '# keep this\n[[requests]]\nkey = "b"\nprovider = "local"\npath = "data/b"\n\n'
        '[[requests]]\nkey = "c"\nprovider = "local"\npath = "data/c"\n',
        encoding="utf-8",
    )
    intent = loads_intent(definition.read_bytes())
    snapshot = Snapshot((), (), intent.fingerprint)
    write_snapshot(tmp_path / files.snapshot, snapshot)
    data = tmp_path / "data"
    data.mkdir()
    (data / "a").write_bytes(b"a")
    cache = tmp_path / "cache"
    cache.write_bytes(b"cached")
    initial = definition.read_bytes()
    with pytest.raises(ValidationError, match="Unknown identifier"):
        remove_requests(intent, ("a", "unknown"))
    assert definition.read_bytes() == initial
    old_snapshot = (tmp_path / files.snapshot).read_bytes()
    transaction = ProjectJournal()
    with transaction.begin(files, expected=transaction.revision(files)) as session:
        session.stage(ProjectMutation(intent=remove_requests(intent, ("a", "c"))))
        session.commit()
    assert "# keep this" in definition.read_text(encoding="utf-8")
    assert (tmp_path / files.snapshot).read_bytes() == old_snapshot
    assert (data / "a").read_bytes() == b"a"
    assert cache.read_bytes() == b"cached"


def test_membership_operations_preserve_other_selections():
    baseline = loads_intent('schema = "mona.intent/1"\n').with_selection(IntentSelection("a", ("one", "two")))
    baseline = baseline.with_selection(IntentSelection("b", ("one", "two")))
    with pytest.raises(OperationError):
        exclude_members(baseline, {"a": ("one",), "b": ("unknown",)})
    updated = exclude_members(baseline, {"a": ("one",)})
    assert updated.selections == (IntentSelection("a", ("two",)), baseline.selections[1])
    assert delete_selections(updated, ("a",)).selections == (baseline.selections[1],)


def test_relocation_and_content_revision_have_distinct_dataset_id_effects():
    first = LogicalInput(
        "id", "data/old", (Source("url", url="https://example.org/old"),), Content.from_bytes(b"old"),
    )
    request = Request("read", "url", url="https://example.org/old")
    baseline = Snapshot(
        (first,), (RequestResolution(request.key, request.fingerprint, (first.id,)),),
        loads_intent('schema = "mona.intent/1"\n').with_request(request).fingerprint,
    )
    relocated = change_placement(baseline, {"id": "data/new"})
    assert relocated.inputs == (replace(first, path="data/new"),)
    assert relocated.dataset_id == baseline.dataset_id
    assert relocated.snapshot_id != baseline.snapshot_id
    revision = adopt_content(relocated, {"id": Content.from_bytes(b"new")})
    assert revision.inputs[0].sources == (Source("local"),)
    assert revision.inputs[0].id == first.id
    assert revision.dataset_id != baseline.dataset_id
