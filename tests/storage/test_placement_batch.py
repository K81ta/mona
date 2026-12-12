"""Large placements checkpoint once and retain durable per-file recovery evidence."""

from collections import Counter
from os import replace as rename
from time import process_time

import pytest

from mona.contracts.common import ExecutionPolicy, InputSet
from mona.contracts.diagnostics import ErrorCode, OperationError
from mona.contracts.storage import (
    MaterializationRequest,
    PlacementConstraints,
    StoreQuery,
)
from mona.core.models import Content, LogicalInput, Source
from mona.core.state import STATE_DIRECTORY, STATE_FILENAME, Ownership, PlacementMethod
from mona.storage import placement, workspace
from mona.storage.cache import PrivateCache
from mona.storage.journal import PLACEMENT_JOURNAL
from mona.storage.service import StorageService

_BODY = b"shared independent source bytes"
_CONTENT = Content.from_bytes(_BODY)
_POLICY = ExecutionPolicy(offline=True)


def _fixture(tmp_path, count):
    cache = PrivateCache(tmp_path / "cache")
    with cache.writer(StoreQuery("test-input", content=_CONTENT)) as writer:
        writer.staging_path.write_bytes(_BODY)
        copy = writer.commit(_CONTENT).path
    source = Source("local")
    inputs = InputSet(tuple(
        LogicalInput(f"input-{index}", f"data/input-{index}", (source,), _CONTENT) for index in range(count)
    ))
    target = tmp_path / "workspace"
    service = StorageService(cache=cache)
    request = MaterializationRequest(inputs, target, requested_method=PlacementMethod.COPY)
    return service, copy, request


def _install(service, request):
    engine = service.materializer
    plan = engine.plan(request, policy=_POLICY)
    return engine.materialize(plan, policy=_POLICY, constraints=PlacementConstraints((request.write_scope,)))


def test_two_thousand_owned_placements_write_only_one_workspace_checkpoint(tmp_path, monkeypatch, record_property):
    service, cas_object, request = _fixture(tmp_path, 2000)
    signals = Counter()
    write = workspace._atomic_write_at
    read = workspace._state
    clear = workspace._clear_journal

    def count_checkpoint(directory, name, data, **kwargs):
        if name == STATE_FILENAME:
            signals["workspace_writes"] += 1
            signals["workspace_bytes"] += len(data)
        return write(directory, name, data, **kwargs)

    def count_reads(root):
        signals["workspace_reads"] += 1
        return read(root)

    def count_frames(root, name, expected):
        if name == PLACEMENT_JOURNAL:
            signals["placement_frames"] += expected.count(b'"schema":"mona.placement-record/1"')
        return clear(root, name, expected)

    monkeypatch.setattr(workspace, "_atomic_write_at", count_checkpoint)
    monkeypatch.setattr(workspace, "_state", count_reads)
    monkeypatch.setattr(workspace, "_clear_journal", count_frames)
    started = process_time()
    result = _install(service, request)
    elapsed = process_time() - started
    record_property("normal_placement_2000_cpu_seconds", elapsed)

    assert result.complete
    assert len(result.placements) == signals["placement_frames"] == 2000
    assert signals["workspace_writes"] == 1
    assert signals["workspace_reads"] <= 5
    assert signals["workspace_bytes"] < 1000 * len(result.placements)
    # The metadata counters isolate the regression. This loose CPU ceiling
    # also detects reinstating quadratic work without enforcing a wall time.
    assert elapsed < 45
    assert cas_object.read_bytes() == _BODY
    for entry in service.workspace.state(request.target).entries:
        path = request.target / entry.path
        assert entry.ownership is Ownership.MONA
        assert path.read_bytes() == _BODY and not path.samefile(cas_object)


def test_recovery_restores_multiple_ownership_records_and_ignores_incomplete_tail(tmp_path, monkeypatch):
    service, cas_object, request = _fixture(tmp_path, 4)
    publish = placement._publish_file
    published = []

    def stop_while_publishing(source, old, destination, new):
        publish(source, old, destination, new)
        published.append(new)
        if len(published) == 3:
            raise KeyboardInterrupt

    with monkeypatch.context() as fault:
        fault.setattr(placement, "_publish_file", stop_while_publishing)
        with pytest.raises(KeyboardInterrupt):
            _install(service, request)
    assert len(published) == 3
    placeholder = tmp_path / "new-inode"
    placeholder.write_bytes(_BODY)
    foreign = request.target / "data" / published[-1]
    rename(placeholder, foreign)

    pending = request.target / STATE_DIRECTORY / PLACEMENT_JOURNAL
    with pending.open("ab") as journal:
        journal.write(b'{"incomplete":')
    with pytest.raises(OperationError) as blocked:
        service.workspace.state(request.target)
    assert blocked.value.diagnostic.code is ErrorCode.RECOVERY_REQUIRED

    assert service.workspace.recover_placements(request.target)
    assert not pending.exists()
    observed = {entry.input_id: entry.ownership for entry in service.workspace.state(request.target).entries}
    assert observed == {installed: Ownership.MONA for installed in published[:-1]}
    assert foreign.read_bytes() == _BODY
    assert _install(service, request).complete
    observed = {entry.input_id: entry.ownership for entry in service.workspace.state(request.target).entries}
    assert set(observed) == {item.id for item in request.inputs.inputs} - {published[-1]}
    assert cas_object.read_bytes() == _BODY


def test_recovery_is_idempotent_after_workspace_checkpoint_before_journal_removal(tmp_path, monkeypatch):
    service, cas_object, request = _fixture(tmp_path, 3)
    with monkeypatch.context() as fault:
        def stop_before_journal_removal(*args):
            raise KeyboardInterrupt
        fault.setattr(workspace, "_clear_journal", stop_before_journal_removal)
        with pytest.raises(KeyboardInterrupt):
            _install(service, request)
    saved = request.target / STATE_DIRECTORY / STATE_FILENAME
    data = saved.read_bytes()
    recorded_identity = saved.stat()
    assert service.workspace.recover_placements(request.target)
    assert saved.read_bytes() == data
    assert saved.stat().st_ino == recorded_identity.st_ino
    assert not service.workspace.recover_placements(request.target)
    assert all(entry.ownership is Ownership.MONA for entry in service.workspace.state(request.target).entries)
    assert cas_object.read_bytes() == _BODY


def test_completed_corrupt_journal_record_blocks_recovery(tmp_path, monkeypatch):
    service, cas_object, request = _fixture(tmp_path, 2)
    record = workspace._WorkspacePlacementBatch.record_placement

    def interrupt(*args):
        record(*args)
        raise KeyboardInterrupt

    with monkeypatch.context() as fault:
        fault.setattr(workspace._WorkspacePlacementBatch, "record_placement", interrupt)
        with pytest.raises(KeyboardInterrupt):
            _install(service, request)
    pending = request.target / STATE_DIRECTORY / PLACEMENT_JOURNAL
    frame = pending.read_bytes().replace(b'"input-0"', b'"changed"')
    pending.write_bytes(frame)

    with pytest.raises(OperationError) as rejected:
        service.workspace.recover_placements(request.target)
    assert rejected.value.diagnostic.code is ErrorCode.TRANSACTION_CONFLICT
    assert pending.read_bytes() == frame
    assert not (request.target / STATE_DIRECTORY / STATE_FILENAME).exists()
    assert (request.target / "data/input-0").read_bytes() == cas_object.read_bytes() == _BODY
    assert not (request.target / "data/input-1").exists()


def test_concurrent_journal_path_replacement_cannot_commit_workspace_state(tmp_path, monkeypatch):
    service, cas_object, request = _fixture(tmp_path, 2)
    record = workspace._WorkspacePlacementBatch.record_placement
    pending = request.target / STATE_DIRECTORY / PLACEMENT_JOURNAL

    def replace_last_journal(batch, installed, identity):
        record(batch, installed, identity)
        if installed.logical_input_id == "input-1":
            replacement = tmp_path / "copied-journal"
            replacement.write_bytes(pending.read_bytes())
            rename(replacement, pending)

    with monkeypatch.context() as fault:
        fault.setattr(workspace._WorkspacePlacementBatch, "record_placement", replace_last_journal)
        result = _install(service, request)
    assert not result.complete
    assert [diagnostic.code for diagnostic in result.diagnostics] == [ErrorCode.RECOVERY_REQUIRED]
    assert not (request.target / STATE_DIRECTORY / STATE_FILENAME).exists()
    assert service.workspace.recover_placements(request.target)
    assert {entry.ownership for entry in service.workspace.state(request.target).entries} == {Ownership.MONA}
    assert cas_object.read_bytes() == _BODY
