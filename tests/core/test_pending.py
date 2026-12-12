import json
import os
import shutil
from dataclasses import replace

import pytest

from mona.core.binding import Binding, Child
from mona.core.canonical import ValidationError, digest
from mona.core.intent import Intent, IntentSelection, Request, read_intent, write_intent
from mona.core.models import Content, LogicalInput, Selection, Source
from mona.core.pending import (
    PendingProject,
    PendingResolution,
    dumps_pending,
    loads_pending,
    read_pending,
    validate_pending_context,
    write_pending,
)
from mona.core.snapshot import (
    ImportedInput,
    ImportRecord,
    RequestResolution,
    Snapshot,
    import_field_fingerprint,
    loads_snapshot,
    read_snapshot,
    write_snapshot,
)
from mona.storage import journal as journal_module


def study_request(**kwargs):
    return Request("reads", "geo", accession="GSE1", distribution="ena_fastq", **kwargs)


def input_for_run(i, content=None, *, member=None, bio_sample=None):
    member = member or f"ERR{i}.fastq.gz"
    source = Source(
        "ena", f"ERR{i}", "ena_fastq", member,
        metadata={"geo_series": "GSE1", "run": f"ERR{i}", "geo_sample": bio_sample or f"GSM{i}"},
    )
    return LogicalInput(f"read-{i}", f"reads/{member}", (source,), content)


def record_for(intent, inputs, base=None, **kwargs):
    request = intent.requests[0]
    return PendingResolution(
        tuple(inputs),
        (RequestResolution(request.key, request.fingerprint, tuple(item.id for item in inputs)),),
        intent.fingerprint,
        base_snapshot_id=None if base is None else base.snapshot_id,
        **kwargs,
    )


def mark(intent, pending):
    return intent.with_pending(pending.pending_id, pending.record_id)


def bytes_for(i):
    return Content.from_bytes(f"synthetic-{i}".encode())


@pytest.fixture
def project(tmp_path):
    intent = Intent((study_request(),))
    write_intent(tmp_path / "mona.toml", intent)
    inputs = tuple(input_for_run(i) for i in range(1, 4))
    return PendingProject(tmp_path), intent, record_for(intent, inputs)


def test_at47_adopted_scope_is_available_on_another_machine(tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    intent = Intent(requests=(study_request(),))
    write_intent(first / "mona.toml", intent)
    pending = record_for(intent, tuple(input_for_run(i) for i in range(1, 101)))
    local = PendingProject(first)
    local.begin(pending)
    progressed = local.pin({"read-1": bytes_for(1), "read-2": bytes_for(2)}, expected_record_id=pending.record_id)
    assert progressed.pending_id == pending.pending_id
    assert progressed.record_id != pending.record_id
    assert len(progressed.unpinned) == 98

    for name in ("mona.toml", "mona.pending.json"):
        shutil.copyfile(first / name, second / name)
    assert not (second / ".mona").exists()
    remote = PendingProject(second)
    moved = remote.read()
    changed_upstream = {f"read-{i}" for i in range(1, 111)}
    assert set(moved.pending.unpinned) == changed_upstream - {"read-1", "read-2"} - {
        f"read-{i}" for i in range(101, 111)
    }
    assert moved.pending.inputs == progressed.inputs
    assert {item.id for item in moved.pending.partial_snapshot(("read-1", "read-2")).inputs} == {"read-1", "read-2"}


def test_at48_pending_is_never_accepted_as_snapshot(project):
    _, intent, pending = project
    wire = dumps_pending(pending)
    assert loads_pending(wire, expected_record_id=pending.record_id) == pending
    with pytest.raises(ValidationError, match="not a snapshot"):
        loads_snapshot(wire)
    with pytest.raises(ValidationError, match="missing pending"):
        validate_pending_context(None, mark(intent, pending), None)
    with pytest.raises(ValidationError, match="pending reference"):
        validate_pending_context(pending, intent, None)
    with pytest.raises(ValidationError, match="current intent"):
        validate_pending_context(pending, mark(Intent((study_request(runs=("ERR1",)),)), pending), None)


def test_at48_progress_cannot_be_switched_to_an_old_valid_record(project):
    ctl, _, pending = project
    ctl.begin(pending)
    progressed = ctl.pin({"read-2": bytes_for(2)}, expected_record_id=pending.record_id)
    assert progressed.pending_id == pending.pending_id
    assert progressed.record_id != pending.record_id
    assert read_intent(ctl.intent_path).pending_record_id == progressed.record_id
    with pytest.raises(ValidationError, match="changed before pinning"):
        ctl.pin({"read-3": bytes_for(3)}, expected_record_id=pending.record_id)
    write_pending(ctl.pending_path, pending, overwrite=True)
    with pytest.raises(ValidationError, match="pending record reference"):
        ctl.read()
    with pytest.raises(ValidationError, match="pending record reference"):
        ctl.recover()


def test_at48_normal_complete_and_missing_checkpoint_states(project):
    ctl, intent, pending = project
    assert ctl.read().pending is None
    assert ctl.read().snapshot is None
    ctl.begin(pending)
    saved = ctl.pending_path.read_bytes()
    ctl.pending_path.unlink()
    with pytest.raises(ValidationError, match="missing Pending"):
        ctl.read()
    ctl.pending_path.write_bytes(saved)
    snapshot = ctl.pin(
        {item.id: bytes_for(i) for i, item in enumerate(pending.inputs, 1)}, expected_record_id=pending.record_id
    )
    assert type(snapshot) is Snapshot
    result = ctl.read()
    assert result.snapshot == snapshot
    assert result.intent == intent
    assert {file.name for file in ctl.root.iterdir() if file.is_file()} == {"mona.toml", "inputs.mona.json"}
    assert ctl.recover() == result


def test_at48_prior_complete_snapshot_survives_partial_progress(project):
    ctl, intent, pending = project
    original = record_for(intent, (input_for_run(1, bytes_for(1)),)).promote()
    write_snapshot(ctl.snapshot_path, original)
    original_raw = ctl.snapshot_path.read_bytes()
    with pytest.raises(ValidationError, match="base snapshot"):
        ctl.begin(pending)
    pending = replace(pending, base_snapshot_id=original.snapshot_id)
    ctl.begin(pending)
    progressed = ctl.pin({"read-1": bytes_for(1)}, expected_record_id=pending.record_id)
    assert ctl.snapshot_path.read_bytes() == original_raw
    assert progressed.base_snapshot_id == original.snapshot_id
    assert ctl.read().snapshot == original
    assert len(progressed.partial_snapshot({"read-1"}).inputs) == 1


def test_independent_pending_body_and_intent_snapshot_references(project):
    _, intent, pending = project
    scope_tamper = pending.to_dict()
    scope_tamper["inputs"][0]["path"] = "new/path.fastq.gz"
    with pytest.raises(ValidationError, match="scope ID mismatch"):
        loads_pending(json.dumps(scope_tamper))
    pin_tamper = pending.to_dict()
    pin_tamper["inputs"][0]["content"] = bytes_for(42).to_dict()
    with pytest.raises(ValidationError, match="record ID mismatch"):
        loads_pending(json.dumps(pin_tamper))
    with pytest.raises(ValidationError, match="expected ID"):
        loads_pending(dumps_pending(pending), expected_record_id=digest("pending-record", []))
    with pytest.raises(ValidationError, match="base snapshot"):
        validate_pending_context(pending, mark(intent, pending), record_for(intent, (input_for_run(1, bytes_for(1)),)).promote())


def test_partial_selection_preserves_roles_and_excludes_unselected_provenance():
    intent = Intent((study_request(),))
    first, second, third, fourth = (
        input_for_run(1, bytes_for(1)), input_for_run(2),
        input_for_run(3), input_for_run(4, bytes_for(4)),
    )
    imported = ImportRecord(digest("snapshot", "prior"), (
        ImportedInput("r1", first.id, {
            "path": import_field_fingerprint("path", first.path),
            "bindings": import_field_fingerprint("bindings", "original binding"),
        }),
        ImportedInput("r2", second.id),
    ))
    pending = record_for(intent, (first, second, third, fourth), bindings=(
        Binding("pair", "Pair", (Child("R1", first.id), Child("R2", second.id))),
        Binding("reference", "ReferenceSet", (Child("genome", third.id), Child("annotation", fourth.id))),
    ), selections=(Selection("pilot", (first.id, second.id)), Selection("excluded", (second.id,))),
        imports=(imported,),
    )
    with pytest.raises(ValidationError, match="unpinned"):
        pending.promote()
    with pytest.raises(ValidationError, match="unpinned"):
        pending.partial_snapshot({first.id, second.id})
    with pytest.raises(ValidationError, match="unpinned"):
        pending.partial_snapshot({third.id, fourth.id})
    selected = pending.partial_snapshot({first.id, fourth.id})
    assert [(item.kind, item.children) for item in selected.bindings] == [
        ("PartialPair", (Child("R1", first.id),)),
        ("PartialReferenceSet", (Child("annotation", fourth.id),)),
    ]
    assert selected.selections == (Selection("pilot", (first.id,)),)
    assert selected.requests[0].members == (first.id, fourth.id)
    copied = selected.imports[0].members
    assert len(copied) == 1
    assert copied[0].target_input_id == first.id
    assert set(copied[0].fingerprints) == {"path"}


def test_pins_cannot_change_the_adopted_scope_or_existing_content(project):
    _, _, pending = project
    progressed = pending.pin({"read-1": bytes_for(1)})
    with pytest.raises(ValidationError, match="change already pinned"):
        progressed.pin({"read-1": bytes_for(2)})
    with pytest.raises(ValidationError, match="outside"):
        progressed.pin({"unknown": bytes_for(2)})
    complete = progressed.pin({"read-2": bytes_for(2), "read-3": bytes_for(3)})
    assert not complete.unpinned
    with pytest.raises(ValidationError, match="fully pinned"):
        dumps_pending(complete)
    assert complete.promote().inputs[0].content == bytes_for(1)


def test_intent_checksums_and_output_are_enforced(project):
    ctl, _, _ = project
    expected = bytes_for(9)
    request = Request("local", "local", path="private/bytes", output="data/example",
                      expected_checksums={"sha256": expected.sha256})
    intent = Intent((request,))
    write_intent(ctl.intent_path, intent, overwrite=True)
    item = LogicalInput("private", "data/example", (Source("local"),))
    pending = record_for(intent, (item,))
    with pytest.raises(ValidationError, match="placement conflicts"):
        ctl.begin(record_for(intent, (replace(item, path="other/output"),)))
    ctl.begin(pending)
    with pytest.raises(ValidationError, match="intent SHA-256"):
        ctl.pin({item.id: bytes_for(8)}, expected_record_id=pending.record_id)
    assert read_pending(ctl.pending_path) == pending
    assert not ctl.snapshot_path.exists()
    assert ctl.pin({item.id: expected}, expected_record_id=pending.record_id).inputs[0].content == expected


def test_archive_selectors_and_declared_relationships_are_enforced(project):
    ctl, _, _ = project
    request = study_request(runs=("ERR1",), samples=("GSM1",), members=("ERR1.fastq.gz",), placement="reads")
    item = input_for_run(1)
    wanted = Selection("pilot", (item.id,))
    intent = Intent((request,), selections=(IntentSelection("pilot", (item.id,)),))
    write_intent(ctl.intent_path, intent, overwrite=True)
    with pytest.raises(ValidationError, match="selections"):
        ctl.begin(record_for(intent, (item,)))
    for wrong in (
        replace(item, sources=(Source("gencode", "GSE1", "ena_fastq", item.sources[0].member),)),
        replace(item, sources=(replace(item.sources[0], distribution="submitted"),)),
        replace(item, sources=(replace(item.sources[0], metadata={"geo_series": "GSE1", "run": "ERR2"}),)),
        input_for_run(1, bio_sample="GSM2"),
    ):
        with pytest.raises(ValidationError, match="concrete source"):
            ctl.begin(record_for(intent, (wrong,), selections=(wanted,)))
    ctl.begin(record_for(intent, (item,), selections=(wanted,)))


def test_requested_member_must_belong_to_matching_archive_source(project):
    ctl, _, _ = project
    request = study_request(members=("selected.fq",))
    intent = Intent((request,))
    write_intent(ctl.intent_path, intent, overwrite=True)
    item = input_for_run(1)
    alternate = Source("gencode", "GRCh38", "reference", "selected.fq")
    different = replace(item, sources=(*item.sources, alternate))
    with pytest.raises(ValidationError, match="outside the requested distribution members"):
        ctl.begin(record_for(intent, (different,)))


def _crash_before_write(monkeypatch, path):
    original = journal_module._atomic_write_at

    def interrupted(directory, name, data, *, overwrite):
        if name == path.name:
            raise OSError("simulated interruption")
        return original(directory, name, data, overwrite=overwrite)

    monkeypatch.setattr(journal_module, "_atomic_write_at", interrupted)


@pytest.mark.parametrize("boundary", ("checkpoint", "intent"))
def test_at54_interrupted_begin_recovers_only_with_journal(project, monkeypatch, boundary):
    ctl, intent, pending = project
    path = ctl.pending_path if boundary == "checkpoint" else ctl.intent_path
    with monkeypatch.context() as scoped:
        _crash_before_write(scoped, path)
        with pytest.raises(OSError, match="simulated interruption"):
            ctl.begin(pending)
    assert read_intent(ctl.intent_path) == intent
    with pytest.raises(ValidationError, match="requires recovery"):
        ctl.read()
    assert ctl.recover().pending == pending
    assert ctl.read().intent == mark(intent, pending)


def test_orphan_checkpoint_without_journal_cannot_be_adopted(project, monkeypatch):
    ctl, intent, pending = project
    with monkeypatch.context() as scoped:
        _crash_before_write(scoped, ctl.intent_path)
        with pytest.raises(OSError):
            ctl.begin(pending)
    shutil.rmtree(ctl.root / ".mona")
    assert read_intent(ctl.intent_path) == intent
    with pytest.raises(ValidationError, match="pending reference"):
        ctl.recover()


def test_at54_interrupted_progress_preserves_exact_scope(project, monkeypatch):
    ctl, _, pending = project
    ctl.begin(pending)
    with monkeypatch.context() as scoped:
        _crash_before_write(scoped, ctl.intent_path)
        with pytest.raises(OSError):
            ctl.pin({"read-1": bytes_for(1)}, expected_record_id=pending.record_id)
    progressed = read_pending(ctl.pending_path)
    assert progressed.pending_id == pending.pending_id
    assert len(progressed.unpinned) == 2
    assert ctl.recover().pending == progressed
    assert ctl.read().intent.pending_record_id == progressed.record_id


@pytest.mark.parametrize("boundary", ("snapshot", "intent", "pending_unlink"))
def test_at54_interrupted_finalization_recovers_exact_snapshot(project, monkeypatch, boundary):
    ctl, intent, pending = project
    previous = record_for(intent, (input_for_run(1, bytes_for(1)),)).promote()
    write_snapshot(ctl.snapshot_path, previous)
    pending = replace(pending, base_snapshot_id=previous.snapshot_id)
    ctl.begin(pending)
    pins = {item.id: bytes_for(i) for i, item in enumerate(pending.inputs, 1)}
    expected = pending.pin(pins).promote()

    with monkeypatch.context() as scoped:
        if boundary == "pending_unlink":
            original = os.unlink

            def interrupted(path, *, dir_fd=None):
                if path == ctl.pending_path.name and dir_fd is not None:
                    raise OSError("simulated interruption")
                return original(path, dir_fd=dir_fd)

            scoped.setattr(os, "unlink", interrupted)
        else:
            _crash_before_write(scoped, ctl.snapshot_path if boundary == "snapshot" else ctl.intent_path)
        with pytest.raises(OSError, match="simulated interruption"):
            ctl.pin(pins, expected_record_id=pending.record_id)
    assert ctl.pending_path.exists()
    assert read_snapshot(ctl.snapshot_path) == (previous if boundary == "snapshot" else expected)
    completed = ctl.recover()
    assert completed.pending is None
    assert completed.snapshot == expected
    assert read_intent(ctl.intent_path) == intent
    assert not ctl.pending_path.exists()


def test_external_comment_edit_blocks_journal_recovery_without_overwrite(project, monkeypatch):
    ctl, _, pending = project
    with monkeypatch.context() as scoped:
        _crash_before_write(scoped, ctl.intent_path)
        with pytest.raises(OSError):
            ctl.begin(pending)
    edited = b"# external edit\n" + ctl.intent_path.read_bytes()
    ctl.intent_path.write_bytes(edited)
    with pytest.raises(ValidationError, match="differ from the transaction journal"):
        ctl.recover()
    assert (ctl.root / ".mona" / journal_module.PROJECT_JOURNAL).is_file()
    assert ctl.intent_path.read_bytes() == edited
    assert read_pending(ctl.pending_path) == pending


def test_journal_does_not_follow_symlink(project, tmp_path):
    ctl, _, pending = project
    external = tmp_path / "elsewhere"
    external.mkdir()
    (ctl.root / ".mona").symlink_to(external, target_is_directory=True)
    with pytest.raises(ValidationError, match="must be a real directory"):
        ctl.begin(pending)
    assert not list(external.iterdir())
    assert not ctl.pending_path.exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory descriptor semantics")
def test_journal_write_stays_on_open_directory_after_symlink_swap(project, tmp_path, monkeypatch):
    ctl, _, pending = project
    external = tmp_path / "elsewhere"
    external.mkdir()
    original = journal_module._atomic_write_at

    def swap_directory(fd, name, data, *, overwrite):
        journal_directory = ctl.root / ".mona"
        journal_directory.rename(ctl.root / ".mona-moved")
        journal_directory.symlink_to(external, target_is_directory=True)
        return original(fd, name, data, overwrite=overwrite)

    monkeypatch.setattr(journal_module, "_atomic_write_at", swap_directory)
    with pytest.raises(ValidationError, match="must be a real directory"):
        ctl.begin(pending)
    assert not list(external.iterdir())
    assert (ctl.root / ".mona-moved/pending-transition.json").is_file()
    assert not ctl.pending_path.exists()


def test_custom_snapshot_filename_is_reserved_for_placement(project):
    ctl, _, pending = project
    custom = PendingProject(ctl.root, snapshot_name="custom.mona.json")
    item = replace(pending.inputs[0], path="CUSTOM.MONA.JSON/nested.fq")
    pending = replace(pending, inputs=(item, *pending.inputs[1:]))
    with pytest.raises(ValidationError, match="overlaps project metadata"):
        custom.begin(pending)
    assert not custom.pending_path.exists()


def test_journal_cannot_request_a_write_to_another_file(project, monkeypatch):
    ctl, _, pending = project
    with monkeypatch.context() as scoped:
        _crash_before_write(scoped, ctl.pending_path)
        with pytest.raises(OSError):
            ctl.begin(pending)
    journal = ctl.root / ".mona/pending-transition.json"
    value = json.loads(journal.read_bytes())
    value["payload"]["changes"][0][0] = "../../unrelated-file"
    value["digest"] = digest(value["schema"], value["payload"])
    journal.write_text(json.dumps(value), encoding="utf-8")
    with pytest.raises(ValidationError, match="Invalid project journal change"):
        ctl.recover()
    assert not ctl.pending_path.exists()
    assert journal.is_file()


def test_pending_keeps_adopted_rediscovery_path_only_for_unedited_request(tmp_path):
    intent = Intent((study_request(placement="reads"),))
    moved = replace(input_for_run(1, bytes_for(1)), path="relocated/file.fastq.gz")
    base = record_for(intent, (moved,)).promote()
    write_intent(tmp_path / "mona.toml", intent)
    write_snapshot(tmp_path / "inputs.mona.json", base)
    project = PendingProject(tmp_path)
    pending = record_for(intent, (moved, input_for_run(2)), base)
    project.begin(pending)
    assert project.read().pending == pending
    completed = project.pin({"read-2": bytes_for(2)}, expected_record_id=pending.record_id)
    assert completed.inputs[0].path == moved.path

    changed = Intent((study_request(placement="updated"),))
    next_pending = record_for(changed, (moved,), completed)
    with pytest.raises(ValidationError, match="outside the requested placement"):
        validate_pending_context(next_pending, mark(changed, next_pending), completed)
    redirected = record_for(intent, (replace(moved, path="different/file.fastq.gz"),), completed)
    with pytest.raises(ValidationError, match="outside the requested placement"):
        validate_pending_context(redirected, mark(intent, redirected), completed)
