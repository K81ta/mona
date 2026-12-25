"""Project transactions retain recoverable Intent, Snapshot and Pending states."""

from dataclasses import replace
from json import loads

import pytest

from mona.contracts.common import ProjectFiles, WriteScope
from mona.contracts.diagnostics import ErrorCode, OperationError
from mona.contracts.resolution import ContentPin
from mona.contracts.storage import ProjectMutation
from mona.core.canonical import ValidationError, canonicalize, digest
from mona.core.intent import Intent, Request, dumps_intent, read_intent, write_intent
from mona.core.models import Content, LogicalInput, Source
from mona.core.pending import PendingResolution, dumps_pending, read_pending
from mona.core.snapshot import RequestResolution, dumps_snapshot, read_snapshot
from mona.resolution.pending import PendingController, load_project
from mona.storage import journal
from mona.storage.cache import PrivateCache
from mona.storage.journal import ProjectJournal
from mona.storage.service import StorageService


def _setup(tmp_path):
    files = ProjectFiles(tmp_path)
    request = Request("study", "url", url="https://example.org/read")
    intent = Intent((request,))
    item = LogicalInput("read", "data/read", (Source("url", url=request.url),))
    adopted = PendingResolution(
        (item,), (RequestResolution(request.key, request.fingerprint, (item.id,)),), intent.fingerprint,
    )
    write_intent(tmp_path / files.intent, intent)
    return files, intent, adopted


def _checkpoint(files, intent, adopted):
    return ProjectMutation(intent=intent.with_pending(adopted.pending_id, adopted.record_id), pending=adopted)


@pytest.mark.parametrize("stop_after", (None, "mona.pending.json", "mona.toml"))
def test_pending_adoption_recovers_at_each_write(tmp_path, monkeypatch, stop_after):
    files, intent, adopted = _setup(tmp_path)
    transaction = ProjectJournal()
    write = journal._atomic_write_at

    def interrupt(directory, name, data, *, overwrite):
        write(directory, name, data, overwrite=overwrite)
        if name == stop_after:
            raise InterruptedError("injected write interruption")

    monkeypatch.setattr(journal, "_atomic_write_at", interrupt)
    with transaction.begin(files, expected=transaction.revision(files)) as session:
        session.stage(_checkpoint(files, intent, adopted))
        if stop_after:
            with pytest.raises(InterruptedError):
                session.commit()
        else:
            session.commit()
    monkeypatch.setattr(journal, "_atomic_write_at", write)
    if stop_after:
        with pytest.raises(OperationError) as blocked:
            transaction.revision(files)
        assert blocked.value.diagnostic.code is ErrorCode.RECOVERY_REQUIRED
    assert transaction.recover(files).recovered is bool(stop_after)
    assert read_pending(tmp_path / files.pending) == adopted


@pytest.mark.parametrize("failure", ("journal", "snapshot", "intent", "pending", "cleanup"))
def test_interrupted_promotion_preserves_adopted_members(tmp_path, monkeypatch, failure):
    files, intent, adopted = _setup(tmp_path)
    old_snapshot = adopted.pin({"read": Content.from_bytes(b"old")}).promote()
    transaction = ProjectJournal()
    with transaction.begin(files, expected=transaction.revision(files)) as session:
        session.stage(ProjectMutation(snapshot=old_snapshot))
        session.commit()
    adopted = replace(adopted, base_snapshot_id=old_snapshot.snapshot_id)
    with transaction.begin(files, expected=transaction.revision(files)) as session:
        session.stage(_checkpoint(files, intent, adopted))
        session.commit()
    promoted = adopted.pin({"read": Content.from_bytes(b"new")}).promote()
    write = journal._atomic_write_at
    unlink = journal.os.unlink
    clear = journal._clear_journal
    phases = {"journal": journal.PROJECT_JOURNAL, "snapshot": files.snapshot, "intent": files.intent}

    def interrupt_write(directory, name, data, *, overwrite):
        write(directory, name, data, overwrite=overwrite)
        if name == phases.get(failure):
            raise InterruptedError("injected commit interruption")

    def interrupt_unlink(name, *args, **kwargs):
        unlink(name, *args, **kwargs)
        if name == files.pending and failure == "pending":
            raise InterruptedError("injected Pending cleanup interruption")

    def interrupt_cleanup(*args):
        raise InterruptedError("injected journal cleanup interruption")

    with transaction.begin(files, expected=transaction.revision(files)) as session:
        session.stage(ProjectMutation(intent=intent, snapshot=promoted, clear_pending=True))
        with monkeypatch.context() as inject:
            inject.setattr(journal, "_atomic_write_at", interrupt_write)
            inject.setattr(journal.os, "unlink", interrupt_unlink)
            if failure == "cleanup":
                inject.setattr(journal, "_clear_journal", interrupt_cleanup)
            with pytest.raises(InterruptedError):
                session.commit()
    assert journal._clear_journal is clear
    if failure == "journal":
        assert read_snapshot(tmp_path / files.snapshot) == old_snapshot
    assert transaction.recover(files).recovered
    assert read_snapshot(tmp_path / files.snapshot) == promoted
    assert not (tmp_path / files.pending).exists()
    assert read_intent(tmp_path / files.intent) == intent
    assert not transaction.recover(files).recovered


def test_external_edit_blocks_commit_and_preserves_edited_bytes(tmp_path):
    files, intent, adopted = _setup(tmp_path)
    transaction = ProjectJournal()
    path = tmp_path / files.intent
    revised = path.read_bytes() + b"# External comment\n"
    with transaction.begin(files, expected=transaction.revision(files)) as session:
        session.stage(_checkpoint(files, intent, adopted))
        path.write_bytes(revised)
        with pytest.raises(OperationError) as error:
            session.commit()
    assert error.value.diagnostic.code is ErrorCode.PROJECT_CHANGED
    assert path.read_bytes() == revised
    assert not (tmp_path / ".mona").exists()


def test_write_scopes_reject_custom_definition_collision(tmp_path):
    files = ProjectFiles(tmp_path, snapshot="trial.mona.json")
    journal = ProjectJournal()
    with pytest.raises(ValidationError, match="overlaps"), journal.begin(
        files, expected=journal.revision(files),
        write_scopes=(WriteScope(tmp_path, ("trial.mona.json/run.fq",)),),
    ):
        pytest.fail("Colliding write scope was accepted")


def test_pending_controller_cannot_bypass_interrupted_transaction(tmp_path, monkeypatch):
    files, intent, adopted = _setup(tmp_path)
    transaction = ProjectJournal()
    before = load_project(files, transaction)
    snapshot = adopted.pin({"read": Content.from_bytes(b"pin")}).promote()
    original = journal._atomic_write_at

    def interrupted(directory, name, data, *, overwrite):
        original(directory, name, data, overwrite=overwrite)
        if name == files.snapshot:
            raise InterruptedError("injected after publishing Snapshot")

    with transaction.begin(files, expected=transaction.revision(files)) as session:
        session.stage(ProjectMutation(intent=Intent(), snapshot=snapshot))
        with monkeypatch.context() as inject:
            inject.setattr(journal, "_atomic_write_at", interrupted)
            with pytest.raises(InterruptedError):
                session.commit()
    with pytest.raises(OperationError) as blocked:
        load_project(files, transaction)
    assert blocked.value.diagnostic.code is ErrorCode.RECOVERY_REQUIRED
    with pytest.raises(OperationError) as blocked:
        PendingController(transaction).adopt(before, adopted)
    assert blocked.value.diagnostic.code is ErrorCode.RECOVERY_REQUIRED
    assert transaction.recover(files).recovered
    recovered = load_project(files, transaction)
    assert recovered.intent != intent
    assert recovered.snapshot == snapshot


def test_recovery_refuses_development_journal_without_replacing_files(tmp_path):
    files, intent, pending = _setup(tmp_path)
    service = StorageService(cache=PrivateCache(tmp_path / "cache"))
    before = service.transaction.revision(files)
    marked = intent.with_pending(pending.pending_id, pending.record_id)
    record = {
        "schema": "mona.pending-transition/1",
        "snapshot_name": files.snapshot,
        "before": {"intent": before.intent_sha256, "snapshot": None, "pending": None},
        "changes": [
            {"file": "pending", "data": dumps_pending(pending).decode("utf-8")},
            {"file": "intent", "data": dumps_intent(marked)},
        ],
    }
    raw = canonicalize({**record, "journal_id": digest("pending-transition", record)})
    path = tmp_path / ".mona" / journal.PROJECT_JOURNAL
    path.parent.mkdir()
    path.write_bytes(raw)
    original = (tmp_path / files.intent).read_bytes()

    with pytest.raises(OperationError) as conflict:
        service.recover(files)

    assert conflict.value.diagnostic.code is ErrorCode.TRANSACTION_CONFLICT
    assert path.read_bytes() == raw
    assert (tmp_path / files.intent).read_bytes() == original
    assert not (tmp_path / files.pending).exists()
    assert not (tmp_path / files.snapshot).exists()


def test_recovery_rejects_rewritten_promotion_before_publishing(tmp_path, monkeypatch):
    files, _, pending = _setup(tmp_path)
    transaction = ProjectJournal()
    ctl = PendingController(transaction)
    adopted = ctl.adopt(load_project(files, transaction), pending)
    original = journal._atomic_write_at

    def stop_after_journal(directory, name, data, *, overwrite):
        original(directory, name, data, overwrite=overwrite)
        if name == journal.PROJECT_JOURNAL:
            raise InterruptedError("injected journal interruption")

    content = Content.from_bytes(b"pin")
    with monkeypatch.context() as patch:
        patch.setattr(journal, "_atomic_write_at", stop_after_journal)
        with pytest.raises(InterruptedError):
            ctl.pin(adopted, (ContentPin("read", content),))

    path = tmp_path / ".mona" / journal.PROJECT_JOURNAL
    payload = loads(path.read_bytes())["payload"]
    approved = pending.pin({"read": content}).promote()
    changed = replace(approved, inputs=(replace(approved.inputs[0], path="other/read"),))
    payload["changes"][0][1] = dumps_snapshot(changed).hex()
    rewritten = journal._journal_bytes("mona.project-transition/1", payload)
    path.write_bytes(rewritten)

    with pytest.raises(ValidationError, match="does not preserve the adopted Pending inputs"):
        transaction.recover(files)

    assert path.read_bytes() == rewritten
    assert not (tmp_path / files.snapshot).exists()
    assert read_intent(tmp_path / files.intent) == adopted.intent
    assert read_pending(tmp_path / files.pending) == pending
