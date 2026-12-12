"""Recovery evidence remains protected across independent deletion operations."""

import os
from concurrent.futures import ThreadPoolExecutor
from multiprocessing import get_context
from threading import Barrier, Event

import pytest

from mona.contracts.common import ExecutionPolicy, InputSet, ProjectFiles
from mona.contracts.diagnostics import ErrorCode, OperationError
from mona.contracts.storage import (
    MaterializationRequest,
    PlacementConstraints,
    StoreQuery,
    Visibility,
)
from mona.core.intent import Intent, Request
from mona.core.models import Content, LogicalInput, Source
from mona.core.snapshot import RequestResolution, Snapshot, write_snapshot
from mona.core.state import PlacementMethod
from mona.storage import placement, workspace
from mona.storage.cache import PrivateCache
from mona.storage.external import ExternalRegistry
from mona.storage.journal import PLACEMENT_JOURNAL, RELEASE_JOURNAL
from mona.storage.service import StorageService

_BODY = b"synthetic independent source bytes"
_PIN = Content.from_bytes(_BODY)
_POLICY = ExecutionPolicy(offline=True)


def _place(service, root, *, project=None, snapshot=None):
    item = LogicalInput("input", "data/input", (Source("local"),), _PIN)
    request = MaterializationRequest(
        InputSet((item,)), root, project=project,
        snapshot_id=snapshot.snapshot_id if snapshot else None, requested_method=PlacementMethod.COPY,
    )
    engine = service.materializer
    return engine.materialize(
        engine.plan(request, policy=_POLICY), policy=_POLICY,
        constraints=PlacementConstraints((request.write_scope,)),
    )


def _seed(cache):
    with cache.writer(StoreQuery(_PIN.id, _PIN)) as writer:
        writer.staging_path.write_bytes(_BODY)
        return writer.commit(_PIN).path


def _project(service, root):
    root.mkdir()
    files = ProjectFiles(root)
    request = Request("input", "local", path="data/input")
    item = LogicalInput("input", request.path, (Source("local"),), _PIN)
    snapshot = Snapshot(
        (item,), (RequestResolution(request.key, request.fingerprint, (item.id,)),), Intent((request,)).fingerprint,
    )
    write_snapshot(files.root / files.snapshot, snapshot)
    placed = _place(service, root, project=files, snapshot=snapshot)
    assert placed.complete, placed
    return files, snapshot, root / item.path


def _release_status(engine, plan):
    try:
        result = engine.release(plan)
    except OperationError as exc:
        assert exc.diagnostic.code is ErrorCode.LAST_KNOWN_COPY
        return False
    assert result.entries[0].released
    return True


def test_releases_cannot_delete_each_others_only_registered_copies(tmp_path, monkeypatch):
    registry = ExternalRegistry(tmp_path / "external.sqlite3")
    cache = PrivateCache(tmp_path / "initial-cache", active_references=lambda _: False,
                         recovery_paths=lambda _: (tmp_path / "project-a/data/input",))
    initial = StorageService(cache=cache)
    _seed(cache)
    projects = tuple(_project(initial, tmp_path / name) for name in ("project-a", "project-b"))
    for _, _, path in projects:
        registry.register_paths(path.parent, (path.name,), visibility=Visibility.USER_PRIVATE)
    cache.remove(cache.plan_removal((_PIN,)))
    assert not cache.object_path(_PIN).exists()

    # Separate or disabled caches still share the locks of the actual files.
    engines = tuple(StorageService(
        cache=PrivateCache(tmp_path / f"separate-{index}", enabled=False), registrations=registry,
    ).workspace for index in range(2))
    plans = tuple(engine.plan_release(files, snapshot, ("input",))
                  for engine, (files, snapshot, _) in zip(engines, projects, strict=True))
    assert all(plan.releasable == ("input",) for plan in plans)
    final_checks = Barrier(2, timeout=5)
    for engine in engines:
        original = engine._other_copies

        def synchronize(*args, original=original, **options):
            if options.get("guards") is not None:
                final_checks.wait()
            return original(*args, **options)

        monkeypatch.setattr(engine, "_other_copies", synchronize)

    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(_release_status, engine, plan) for engine, plan in zip(engines, plans, strict=True)]
        results = tuple(future.result(timeout=10) for future in futures)
    assert sum(results) < 2
    assert any(path.exists() and path.read_bytes() == _BODY for _, _, path in projects)
    assert not list(tmp_path.rglob(RELEASE_JOURNAL))


def test_cache_remove_protects_a_manual_path_against_release_with_another_cache(tmp_path, monkeypatch):
    registry = ExternalRegistry(tmp_path / "external.sqlite3")
    original = tmp_path / "project/data/input"
    cache = PrivateCache(tmp_path / "removable", active_references=lambda _: False, recovery_paths=lambda _: (original,))
    cached = _seed(cache)
    files, snapshot, _ = _project(StorageService(cache=cache), tmp_path / "project")
    registry.register_paths(cached.parent, (cached.name,), visibility=Visibility.USER_PRIVATE)
    alternate = StorageService(cache=PrivateCache(tmp_path / "other", enabled=False), registrations=registry)
    release = alternate.workspace.plan_release(files, snapshot, ("input",))
    flush = cache.plan_removal((_PIN,))
    assert release.releasable and flush.items[0].safe
    proof_ready = Event()
    release_checked = Event()
    original_basis = cache._removal_basis

    def checked_basis(content, guards=None):
        result = original_basis(content, guards)
        if guards is not None:
            assert result[0].safe
            proof_ready.set()
            assert release_checked.wait(5)
        return result

    monkeypatch.setattr(cache, "_removal_basis", checked_basis)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(cache.remove, flush)
        try:
            assert proof_ready.wait(5)
            assert not _release_status(alternate.workspace, release)
        finally:
            release_checked.set()
        assert future.result(timeout=10).entries == 0
    assert original.read_bytes() == _BODY
    assert not cached.exists()
    assert not (files.root / ".mona" / RELEASE_JOURNAL).exists()


def _hard_exit(target):
    process = get_context("fork").Process(target=target)
    process.start()
    try:
        process.join(10)
        assert process.exitcode == 79
    finally:
        if process.is_alive():
            process.kill()
            process.join(10)


@pytest.mark.parametrize("phase", ["empty", "staged", "before-publication", "after-publication"])
def test_hard_exit_reclaims_recorded_stage_and_preserves_contents(tmp_path, phase):
    cache = PrivateCache(tmp_path / "cache")
    cached = _seed(cache)
    root = tmp_path / "workspace"
    service = StorageService(cache=cache)

    def child():
        if phase == "empty":
            placement._stage_choice = lambda *args: os._exit(79)
        elif phase == "staged":
            workspace._WorkspacePlacementBatch.prepare_placement = lambda *args: os._exit(79)
        elif phase == "before-publication":
            placement._publish_file = lambda *args: os._exit(79)
        else:
            publish = placement._publish_file
            def exit_after_publish(*args):
                publish(*args)
                os._exit(79)
            placement._publish_file = exit_after_publish
        _place(service, root)

    _hard_exit(child)
    _, = root.glob("data/.mona-stage-*")
    journal = root / ".mona" / PLACEMENT_JOURNAL
    assert journal.is_file()
    assert (root / "data/input").exists() is (phase == "after-publication")
    assert service.workspace.recover_placements(root)
    assert not list(root.glob("data/.mona-stage-*"))
    assert not journal.exists()
    assert _place(service, root).complete
    assert (root / "data/input").read_bytes() == cached.read_bytes() == _BODY


@pytest.mark.parametrize("replacement", ["file", "directory"])
def test_recovery_leaves_replacements_with_new_inodes_alone(tmp_path, replacement):
    cache = PrivateCache(tmp_path / "cache")
    cached = _seed(cache)
    root = tmp_path / "workspace"
    service = StorageService(cache=cache)

    def child():
        placement._publish_file = lambda *args: os._exit(79)
        _place(service, root)

    _hard_exit(child)
    stage, = root.glob("data/.mona-stage-*")
    if replacement == "directory":
        stage.rename(tmp_path / "moved-stage")
        stage.mkdir(mode=0o700)
    else:
        (stage / "file").rename(tmp_path / "moved-file")
    user_file = stage / "file"
    user_file.write_bytes(b"user-owned stage replacement")
    before = user_file.stat()
    assert service.workspace.recover_placements(root)
    assert user_file.stat() == before
    assert user_file.read_bytes() == b"user-owned stage replacement"
    assert cached.read_bytes() == _BODY
    assert _place(service, root).complete


def test_exit_between_staging_directory_creation_and_first_record_cannot_leak_bytes(tmp_path):
    cache = PrivateCache(tmp_path / "cache")
    cached = _seed(cache)
    root = tmp_path / "workspace"
    service = StorageService(cache=cache)

    def child():
        append = workspace._WorkspacePlacementBatch._append_frame

        def exit_before_stage_record(batch, schema, payload):
            if schema == workspace._STAGE_DIRECTORY_SCHEMA:
                os._exit(79)
            append(batch, schema, payload)

        workspace._WorkspacePlacementBatch._append_frame = exit_before_stage_record
        _place(service, root)

    _hard_exit(child)
    empty, = root.glob("data/.mona-stage-*")
    assert list(empty.iterdir()) == []
    # No inode evidence survived for this allocation. Recovery leaves it alone.
    assert not service.workspace.recover_placements(root)
    assert _place(service, root).complete
    assert list(empty.iterdir()) == []
    assert (root / "data/input").read_bytes() == cached.read_bytes() == _BODY
