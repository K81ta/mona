"""Workspace observations and release retain data and ownership boundaries."""

import os
import shutil
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event

import pytest

from mona.contracts.common import ExecutionPolicy, InputSet, ProjectFiles
from mona.contracts.diagnostics import ErrorCode, OperationError
from mona.contracts.storage import (
    Placement,
    PlacementAction,
    RediscoveryRequest,
    StorageTier,
    StoreQuery,
)
from mona.core.canonical import ValidationError
from mona.core.intent import Intent, Request
from mona.core.models import Content, LogicalInput, Source
from mona.core.snapshot import RequestResolution, Snapshot, write_snapshot
from mona.core.state import (
    Availability,
    FileIdentity,
    Ownership,
    PlacementMethod,
    Verification,
)
from mona.storage import workspace
from mona.storage.cache import PrivateCache
from mona.storage.service import StorageService
from mona.storage.workspace import RecoveryKind, WorkspaceEngine


def _snapshot(paths, *, data=b"original", source=None):
    source = Source("local") if source is None else source
    inputs = tuple(LogicalInput(f"data-{n}", path, (source,), Content.from_bytes(data)) for n, path in enumerate(paths))
    requests = tuple(Request(f"data-{n}", "local", path=path) for n, path in enumerate(paths))
    resolutions = tuple(
        RequestResolution(request.key, request.fingerprint, (item.id,))
        for request, item in zip(requests, inputs, strict=True)
    )
    return Snapshot(inputs, resolutions, Intent(requests).fingerprint)


def _place(engine, files, snapshot, item, data, *, record=True):
    destination = files.root / item.path
    destination.parent.mkdir(parents=True, exist_ok=True)
    staged = files.root / ".fixture-staged-copy"
    staged.write_bytes(data)
    placement = Placement(item.id, item.path, PlacementAction.INSTALL, PlacementMethod.COPY, item.content)
    with engine.mutation(files.root, project=files):
        engine.prepare_placement(files.root, placement, snapshot.snapshot_id, FileIdentity.from_stat(staged.stat()))
        os.link(staged, destination)
        staged.unlink()
        if record:
            engine.record_placement(
                files.root, placement, snapshot.snapshot_id, FileIdentity.from_stat(destination.stat()),
            )
    return destination


def test_rebuild_loses_ownership_evidence_without_touching_bytes(tmp_path):
    files = ProjectFiles(tmp_path)
    snapshot = _snapshot(("data/one", "data/missing"))
    write_snapshot(tmp_path / files.snapshot, snapshot)
    engine = WorkspaceEngine()
    target = _place(engine, files, snapshot, snapshot.inputs[0], b"original")
    assert engine.inspect(files, snapshot, verify=True).entries[0].ownership is Ownership.MONA
    original = target.stat()
    shutil.rmtree(tmp_path / ".mona")
    rebuilt = engine.rebuild(files, snapshot, verify=True)
    assert rebuilt.entries[0].verification is Verification.VERIFIED
    assert rebuilt.entries[0].ownership is Ownership.UNKNOWN
    assert rebuilt.entries[1].availability is Availability.MISSING
    assert target.stat() == original
    assert engine.state(tmp_path) == rebuilt
    assert not engine.plan_release(files, snapshot, (snapshot.inputs[0].id,)).releasable


def test_fast_observation_never_hashes_and_strict_observation_detects_same_size_changes(tmp_path, monkeypatch):
    files = ProjectFiles(tmp_path)
    snapshot = _snapshot(("data",))
    path = tmp_path / "data"
    path.write_bytes(b"modified")
    engine = WorkspaceEngine()
    with monkeypatch.context() as inject:
        inject.setattr(workspace, "sha256", lambda: pytest.fail("Fast observation hashed file contents"))
        assert engine.inspect(files, snapshot).entries[0].verification is Verification.NOT_CHECKED
    assert engine.inspect(files, snapshot, verify=True).entries[0].verification is Verification.MISMATCH
    path.write_bytes(b"extra long revision")
    change = engine.diagnose_change(files, snapshot, snapshot.inputs[0].id)
    assert change.expected == Content.from_bytes(b"original")
    assert change.measured == Content.from_bytes(b"extra long revision")
    assert change.diagnostic.code is ErrorCode.CONTENT_MISMATCH
    assert engine.inspect(files, snapshot).entries[0].verification is Verification.MISMATCH
    assert path.read_bytes() == b"extra long revision"


def test_rediscovery_hashes_only_explicit_same_size_files(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    files = ProjectFiles(project)
    snapshot = _snapshot(("data",))
    item = snapshot.inputs[0]
    movable = project / item.path
    movable.write_bytes(b"original")
    source = tmp_path / "requested"
    source.mkdir()
    moved = source / "moved"
    movable.rename(moved)
    (source / "different-size").write_bytes(b"x")
    (source / "wrong").write_bytes(b"modified")
    hidden = tmp_path / "not-requested"
    hidden.mkdir()
    (hidden / "duplicate").write_bytes(b"original")
    (source / "linked-tree").symlink_to(hidden, target_is_directory=True)
    hash_file = workspace._observe
    hashed = []

    def tracked(root, path, **kwargs):
        if kwargs.get("verify"):
            hashed.append(path)
        return hash_file(root, path, **kwargs)

    engine = WorkspaceEngine()
    with monkeypatch.context() as inject:
        inject.setattr(workspace, "_observe", tracked)
        locations = engine.rediscover(RediscoveryRequest((item.content,), roots=(source,)), policy=ExecutionPolicy())
    assert hashed == ["moved", "wrong"]
    assert [location.path for location in locations] == [moved]
    assert engine.reassociate(item.content, moved).tier is StorageTier.REGISTERED
    (assessment,) = engine.assess(files, InputSet((item,)), rediscovered=locations)
    assert assessment.pinned and assessment.requested
    assert assessment.entry.availability is Availability.MISSING
    assert assessment.moved == locations
    assert assessment.recovery == (RecoveryKind.REGISTERED,)
    assert not movable.exists()


def test_release_requires_independent_copy_through_whole_batch(tmp_path):
    files = ProjectFiles(tmp_path)
    snapshot = _snapshot(("a", "b"), source=Source("url", url="https://example.org/data"))
    write_snapshot(tmp_path / files.snapshot, snapshot)
    engine = WorkspaceEngine()
    first, second = snapshot.inputs
    one = _place(engine, files, snapshot, first, b"original")
    two = _place(engine, files, snapshot, second, b"original")
    entire = engine.plan_release(files, snapshot, (first.id, second.id))
    assert not entire.releasable
    assert {diagnostic.code for diagnostic in entire.diagnostics} == {ErrorCode.LAST_KNOWN_COPY}
    with pytest.raises(OperationError):
        engine.release(entire)
    assert one.read_bytes() == two.read_bytes() == b"original"
    with pytest.raises(OperationError):
        engine.plan_release(files, snapshot, (first.id, "unknown"))
    assert one.exists() and two.exists()


def test_release_persists_across_snapshot_changes_and_preserves_pin(tmp_path):
    files = ProjectFiles(tmp_path)
    snapshot = _snapshot(("data/first", "data/second"))
    write_snapshot(tmp_path / files.snapshot, snapshot)
    engine = WorkspaceEngine()
    first, second = snapshot.inputs
    destination = _place(engine, files, snapshot, first, b"original")
    (tmp_path / second.path).write_bytes(b"original")
    original = (tmp_path / files.snapshot).read_bytes()
    released = engine.release(engine.plan_release(files, snapshot, (first.id,)))
    assert not destination.exists()
    assert released.entries[0].released
    assert (tmp_path / files.snapshot).read_bytes() == original
    advanced = replace(snapshot, inputs=(replace(first, path="new-name"), second))
    rebuilt = engine.rebuild(files, advanced)
    assert rebuilt.entries[0].released and rebuilt.entries[0].path == "new-name"
    assert (tmp_path / second.path).read_bytes() == b"original"


def test_replaced_owned_file_cannot_be_released_even_with_same_bytes(tmp_path):
    files = ProjectFiles(tmp_path)
    snapshot = _snapshot(("data", "second"))
    write_snapshot(tmp_path / files.snapshot, snapshot)
    engine = WorkspaceEngine()
    first, second = snapshot.inputs
    own = _place(engine, files, snapshot, first, b"original")
    (tmp_path / second.path).write_bytes(b"original")
    foreign = tmp_path / "foreign"
    foreign.write_bytes(b"original")
    plan = engine.plan_release(files, snapshot, (first.id,))
    foreign.replace(own)
    with pytest.raises(OperationError) as blocked:
        engine.release(plan)
    assert blocked.value.diagnostic.code is ErrorCode.OWNERSHIP_UNKNOWN
    assert own.read_bytes() == b"original"


def test_release_recovery_reuses_parked_bytes_after_interruption(tmp_path, monkeypatch):
    files = ProjectFiles(tmp_path)
    snapshot = _snapshot(("a", "b"))
    write_snapshot(tmp_path / files.snapshot, snapshot)
    engine = WorkspaceEngine()
    first, second = snapshot.inputs
    one = _place(engine, files, snapshot, first, b"original")
    two = _place(engine, files, snapshot, second, b"original")
    plan = engine.plan_release(files, snapshot, (first.id,))
    with monkeypatch.context() as inject:
        def interrupt(*args, **kwargs):
            raise InterruptedError("injected before Workspace state commit")

        inject.setattr(workspace, "_save", interrupt)
        with pytest.raises(InterruptedError):
            engine.release(plan)
    assert not one.exists()
    assert len(tuple(tmp_path.glob(".mona-stage-release-*"))) == 1
    assert two.read_bytes() == b"original"
    with pytest.raises(OperationError) as blocked:
        engine.inspect(files, snapshot)
    assert blocked.value.diagnostic.code is ErrorCode.RECOVERY_REQUIRED
    assert engine.recover_release(files).entries[0].released
    assert not tuple(tmp_path.glob(".mona-stage-release-*"))


def test_interrupted_placement_is_recovered_by_matching_staged_node(tmp_path):
    files = ProjectFiles(tmp_path)
    snapshot = _snapshot(("data",))
    engine = WorkspaceEngine()
    item = snapshot.inputs[0]
    placed = _place(engine, files, snapshot, item, b"original", record=False)
    with pytest.raises(OperationError) as blocked:
        engine.inspect(files, snapshot)
    assert blocked.value.diagnostic.code is ErrorCode.RECOVERY_REQUIRED
    with engine.mutation(tmp_path, project=files):
        assert engine.state(tmp_path).entries[0].ownership is Ownership.MONA
    assert placed.read_bytes() == b"original"


def test_workspace_refuses_symlink_parent_and_custom_snapshot_metadata(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    external = tmp_path / "external"
    external.mkdir()
    original = external / "file"
    original.write_bytes(b"original")
    (project / "link").symlink_to(external, target_is_directory=True)
    files = ProjectFiles(project, snapshot="custom.mona.json")
    engine = WorkspaceEngine()
    snapshot = _snapshot(("link/file",))
    assert engine.rebuild(files, snapshot, verify=True).entries[0].availability is Availability.CONFLICT
    assert original.read_bytes() == b"original"
    with pytest.raises(ValidationError, match="overlaps"):
        engine.rebuild(files, _snapshot(("custom.mona.json/data",)))


def test_release_rolls_foreign_node_back_after_move_race(tmp_path, monkeypatch):
    files = ProjectFiles(tmp_path)
    snapshot = _snapshot(("a", "b"))
    write_snapshot(tmp_path / files.snapshot, snapshot)
    engine = WorkspaceEngine()
    first, second = snapshot.inputs
    target = _place(engine, files, snapshot, first, b"original")
    (tmp_path / second.path).write_bytes(b"original")
    plan = engine.plan_release(files, snapshot, (first.id,))
    rename = workspace._rename_noreplace

    def replace_before_move(parent, source, destination, name):
        if source == target.name:
            target.rename(tmp_path / "old-original")
            target.write_bytes(b"external")
        rename(parent, source, destination, name)

    with monkeypatch.context() as inject:
        inject.setattr(workspace, "_rename_noreplace", replace_before_move)
        with pytest.raises(OperationError) as blocked:
            engine.release(plan)
    assert blocked.value.diagnostic.code is ErrorCode.PATH_CONFLICT
    assert target.read_bytes() == b"external"
    assert (tmp_path / "old-original").read_bytes() == b"original"
    assert not tuple(tmp_path.glob(".mona-stage-release-*"))


def test_restore_pinned_keeps_modified_original_in_explicit_backup(tmp_path):
    files = ProjectFiles(tmp_path)
    snapshot = _snapshot(("target",))
    write_snapshot(tmp_path / files.snapshot, snapshot)
    source = tmp_path / "source"
    source.write_bytes(b"original")
    target = tmp_path / "target"
    target.write_bytes(b"research changes")
    engine = WorkspaceEngine()
    located = engine.rediscover(
        RediscoveryRequest((snapshot.inputs[0].content,), files=(source,)), policy=ExecutionPolicy(),
    )
    change = engine.diagnose_change(files, snapshot, snapshot.inputs[0].id, rediscovered=located)
    assert change.available == located
    state = engine.restore_pinned(files, snapshot, snapshot.inputs[0].id, source, backup="changed")
    assert state.entries[0].ownership is Ownership.MONA
    assert target.read_bytes() == source.read_bytes() == b"original"
    assert (tmp_path / "changed").read_bytes() == b"research changes"
    assert not tuple(tmp_path.glob(".mona-stage-restore-*"))


def test_restore_interruption_and_collision_preserve_all_content(tmp_path, monkeypatch):
    files = ProjectFiles(tmp_path)
    snapshot = _snapshot(("target",))
    write_snapshot(tmp_path / files.snapshot, snapshot)
    source = tmp_path / "source"
    source.write_bytes(b"original")
    target = tmp_path / "target"
    target.write_bytes(b"research changes")
    engine = WorkspaceEngine()
    link = workspace.os.link

    def interrupt_publication(old, new, *args, **kwargs):
        if new == "target":
            target.write_bytes(b"new external file")
            raise FileExistsError("injected concurrent destination writer")
        link(old, new, *args, **kwargs)

    with monkeypatch.context() as inject:
        inject.setattr(workspace.os, "link", interrupt_publication)
        with pytest.raises(OperationError) as blocked:
            engine.restore_pinned(files, snapshot, snapshot.inputs[0].id, source, backup="changed")
    assert blocked.value.diagnostic.code is ErrorCode.PATH_CONFLICT
    assert target.read_bytes() == b"new external file"
    assert (tmp_path / "changed").read_bytes() == b"research changes"
    with pytest.raises(OperationError):
        engine.recover_restore(files)
    assert target.read_bytes() == b"new external file"
    target.rename(tmp_path / "external")
    assert engine.recover_restore(files).entries[0].ownership is Ownership.MONA
    assert target.read_bytes() == b"original"
    assert (tmp_path / "external").read_bytes() == b"new external file"
    assert (tmp_path / "changed").read_bytes() == b"research changes"
    assert not tuple(tmp_path.glob(".mona-stage-restore-*"))


def test_interrupted_release_without_alternate_restores_the_parked_copy(tmp_path, monkeypatch):
    files = ProjectFiles(tmp_path)
    snapshot = _snapshot(("a", "b"))
    write_snapshot(tmp_path / files.snapshot, snapshot)
    engine = WorkspaceEngine()
    first, second = snapshot.inputs
    one = _place(engine, files, snapshot, first, b"original")
    two = _place(engine, files, snapshot, second, b"original")
    plan = engine.plan_release(files, snapshot, (first.id,))
    with monkeypatch.context() as inject:
        def interrupt(*args, **kwargs):
            raise InterruptedError("injected before Workspace state commit")

        inject.setattr(workspace, "_save", interrupt)
        with pytest.raises(InterruptedError):
            engine.release(plan)
    assert not one.exists()
    two.unlink()
    recovered = engine.recover_release(files)
    assert not recovered.entries[0].released
    assert one.read_bytes() == b"original"
    assert not tuple(tmp_path.glob(".mona-stage-release-*"))


def test_release_and_cache_gc_cannot_both_remove_the_last_copies(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    files = ProjectFiles(project)
    snapshot = _snapshot(("managed",))
    item, = snapshot.inputs
    path = project / item.path
    cache = PrivateCache(
        tmp_path / "cache", active_references=lambda content: False, recovery_paths=lambda content: (path,),
    )
    engine = StorageService(cache=cache).workspace
    write_snapshot(project / files.snapshot, snapshot)
    _place(engine, files, snapshot, item, b"original")
    with cache.writer(StoreQuery(item.id, item.content)) as writer:
        writer.staging_path.write_bytes(b"original")
        writer.commit(item.content)
    release = engine.plan_release(files, snapshot, (item.id,))
    gc = cache.plan_removal((item.content,))
    assert gc.items[0].safe and release.releasable == (item.id,)

    verified_under_guard = Event()
    gc_started = Event()
    resume_release = Event()
    original = engine._other_copies

    def wait_under_guard(*args, **kwargs):
        result = original(*args, **kwargs)
        if kwargs["cache_guarded"]:
            verified_under_guard.set()
            assert resume_release.wait(5)
        return result

    def remove_cache():
        gc_started.set()
        return cache.remove(gc)

    monkeypatch.setattr(engine, "_other_copies", wait_under_guard)
    with ThreadPoolExecutor(2) as executor:
        releasing = executor.submit(engine.release, release)
        try:
            assert verified_under_guard.wait(5)
            removing = executor.submit(remove_cache)
            assert gc_started.wait(5)
            assert not removing.done()
        finally:
            resume_release.set()
        assert releasing.result(5).entries[0].released
        with pytest.raises(OperationError) as blocked:
            removing.result(5)
    assert blocked.value.diagnostic.code is ErrorCode.LAST_KNOWN_COPY
    assert not path.exists()
    assert cache.object_path(item.content).read_bytes() == b"original"
