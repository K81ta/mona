"""Exercise shared recovery across project and workspace storage."""

from dataclasses import replace

import pytest

from mona.contracts.common import ProjectFiles
from mona.contracts.diagnostics import ErrorCode, OperationError
from mona.contracts.resolution import ContentPin
from mona.contracts.storage import ProjectMutation
from mona.core.intent import Intent, Request, write_intent
from mona.core.models import Content, LogicalInput, Source
from mona.core.pending import PendingResolution
from mona.core.snapshot import RequestResolution, read_snapshot
from mona.resolution.pending import PendingController, load_project
from mona.storage import journal
from mona.storage.cache import PrivateCache
from mona.storage.service import StorageService


def test_interrupted_pending_commit_blocks_project_and_workspace_until_shared_recovery(tmp_path, monkeypatch):
    files = ProjectFiles(tmp_path, snapshot="reads.mona.json")
    request = Request("reads", "url", url="https://datasets.example.org/reads")
    intent = Intent((request,))
    write_intent(tmp_path / files.intent, intent)
    input_ = LogicalInput("reads", "data/reads", (Source("url", url=request.url),))
    mapping = RequestResolution(request.key, request.fingerprint, (input_.id,))
    pending = PendingResolution((input_,), (mapping,), intent.fingerprint)
    service = StorageService(cache=PrivateCache(tmp_path / "cache"))
    pin = Content.from_bytes(b"base")
    base = pending.pin({input_.id: pin}).promote()
    with service.transaction.begin(files, expected=service.transaction.revision(files)) as session:
        session.stage(ProjectMutation(snapshot=base))
        original = session.commit()
    pending = replace(pending, base_snapshot_id=base.snapshot_id)

    controller = PendingController(service.transaction)
    state = load_project(files, service.transaction)
    write_pending = journal._atomic_write_at

    def stop_after_checkpoint(directory, name, data, *, overwrite):
        write_pending(directory, name, data, overwrite=overwrite)
        if name == files.pending:
            raise InterruptedError("Injected interruption after writing Pending")

    with monkeypatch.context() as injected:
        injected.setattr(journal, "_atomic_write_at", stop_after_checkpoint)
        with pytest.raises(InterruptedError):
            controller.adopt(state, pending)
    with pytest.raises(OperationError) as revision_rejected:
        service.transaction.revision(files)
    assert revision_rejected.value.diagnostic.code is ErrorCode.RECOVERY_REQUIRED
    with pytest.raises(OperationError) as begin_rejected, service.transaction.begin(files, expected=original):
        pytest.fail("A second writer bypassed the interrupted checkpoint")
    assert begin_rejected.value.diagnostic.code is ErrorCode.RECOVERY_REQUIRED
    with pytest.raises(OperationError) as inspect_rejected:
        service.workspace.inspect(files, base)
    assert inspect_rejected.value.diagnostic.code is ErrorCode.RECOVERY_REQUIRED

    recovered = service.transaction.recover(files)
    assert recovered.recovered is True
    assert recovered.revision == service.transaction.revision(files)
    reopened = load_project(files, service.transaction)
    assert reopened.pending == pending
    assert service.workspace.inspect(files, base).snapshot_id == base.snapshot_id

    updated = controller.pin(reopened, (ContentPin(input_.id, Content.from_bytes(b"current")),))
    assert read_snapshot(tmp_path / files.snapshot) == updated.snapshot
    assert not service.transaction.recover(files).recovered


@pytest.mark.parametrize("winner", ("release", "gc"))
def test_cache_gc_and_workspace_release_leave_an_independent_copy(tmp_path, winner):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager
    from threading import Event, current_thread

    from mona.contracts.common import ExecutionPolicy, InputSet
    from mona.contracts.storage import (
        MaterializationRequest,
        PlacementConstraints,
        StoreQuery,
    )
    from mona.core.state import PlacementMethod

    first_locked = Event()
    second_waiting = Event()
    continue_first = Event()
    files = ProjectFiles(tmp_path / "study")
    files.root.mkdir()
    placed = files.root / "reads"
    payload = b"only two independent copies"
    content = Content.from_bytes(payload)

    class ObservedCache(PrivateCache):
        @contextmanager
        def _maintenance_lock(self, *, shared, create):
            participant = current_thread().name.split("_", 1)[0]
            if participant in {"release", "gc"} and participant != winner:
                second_waiting.set()
            with super()._maintenance_lock(shared=shared, create=create):
                if participant == winner:
                    first_locked.set()
                    if not continue_first.wait(timeout=10):
                        raise TimeoutError("Concurrent removal did not reach the maintenance lock")
                yield

    cache = ObservedCache(
        tmp_path / "cache", active_references=lambda _: False, recovery_paths=lambda _: (placed,),
    )
    with cache.writer(StoreQuery("reads", content)) as writer:
        writer.staging_path.write_bytes(payload)
        cached = writer.commit(content).path
    service = StorageService(cache=cache)
    intent = Intent()
    source = Source("local")
    item = LogicalInput("reads", placed.name, (source,), content)
    request = Request("reads", "local", path="reads")
    resolution = RequestResolution(request.key, request.fingerprint, (item.id,))
    snapshot = PendingResolution((replace(item, content=None),), (resolution,), intent.fingerprint)
    snapshot = snapshot.pin({item.id: content}).promote()
    with service.transaction.begin(files, expected=service.transaction.revision(files)) as session:
        session.stage(ProjectMutation(snapshot=snapshot))
        session.commit()
    policy = ExecutionPolicy(offline=True)
    materialize = MaterializationRequest(
        InputSet(snapshot.inputs), files.root, snapshot.snapshot_id,
        requested_method=PlacementMethod.COPY, project=files,
    )
    placement = service.materializer.plan(materialize, policy=policy)
    assert service.materializer.materialize(
        placement, policy=policy, constraints=PlacementConstraints((materialize.write_scope,))
    ).complete
    release = service.workspace.plan_release(files, snapshot, (item.id,))
    removal = cache.plan_removal((content,))
    assert release.releasable == (item.id,)
    assert removal.items[0].safe

    actions = {"release": lambda: service.workspace.release(release), "gc": lambda: cache.remove(removal)}
    loser = next(participant for participant in actions if participant != winner)
    with (
        ThreadPoolExecutor(1, thread_name_prefix=winner) as first,
        ThreadPoolExecutor(1, thread_name_prefix=loser) as second,
    ):
        successful = first.submit(actions[winner])
        try:
            assert first_locked.wait(timeout=10)
            refused = second.submit(actions[loser])
            assert second_waiting.wait(timeout=10)
        finally:
            continue_first.set()
        successful.result(timeout=10)
        with pytest.raises(OperationError) as failure:
            refused.result(timeout=10)
        assert failure.value.diagnostic.code is ErrorCode.LAST_KNOWN_COPY

    survivor, removed = (cached, placed) if winner == "release" else (placed, cached)
    assert survivor.read_bytes() == payload
    assert not removed.exists()
