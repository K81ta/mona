import errno
import fcntl
import os
from dataclasses import replace
from pathlib import Path

import pytest

from mona.contracts.common import (
    ExecutionPolicy,
    InputSet,
    ProjectFiles,
    WritePurpose,
    WriteScope,
)
from mona.contracts.diagnostics import ErrorCode
from mona.contracts.storage import (
    LocatedContent,
    LookupStatus,
    MaterializationRequest,
    PlacementAction,
    PlacementConstraints,
    PlacementMode,
    StorageTier,
    StoreLookup,
    StoreQuery,
)
from mona.core.models import Content, LogicalInput, Source
from mona.core.state import (
    Availability,
    Ownership,
    PlacementMethod,
    Verification,
    WorkspaceEntry,
    WorkspaceState,
    write_state,
)
from mona.storage import placement
from mona.storage.cache import PrivateCache
from mona.storage.placement import PlacementEngine
from mona.storage.service import StorageService
from mona.storage.workspace import WorkspaceEngine

SOURCE = Source("url", url="https://downloads.example.org/input")
POLICY = ExecutionPolicy(offline=True)


class LocalStore:
    def __init__(self):
        self.locations = {}
        self.lookups = []

    def add(self, path, value, *, tier=StorageTier.REGISTERED, trusted=False):
        path.write_bytes(value)
        content = Content.from_bytes(value)
        location = LocatedContent(path, tier, LookupStatus.VERIFIED_RECORD, content, trusted_readonly=trusted)
        self.locations.setdefault(content, []).append(location)
        return content

    def find(self, queries, *, policy):
        self.lookups.extend(queries)
        return tuple(StoreLookup(query.key, tuple(self.locations.get(query.content, ()))) for query in queries)


@pytest.fixture
def files(tmp_path):
    base = tmp_path.resolve()
    original = base / "original"
    original.mkdir()
    store = LocalStore()
    inputs = tuple(
        LogicalInput(name, f"data/{name}", (SOURCE,), store.add(original / name, name.encode()))
        for name in ("a", "b", "c")
    )
    return base, original, store, inputs


def _request(target, inputs, *, exact=False, method=PlacementMethod.COPY, **kwargs):
    return MaterializationRequest(
        InputSet(tuple(inputs)), target, mode=PlacementMode.STRICT if exact else PlacementMode.NORMAL,
        requested_method=method, **kwargs,
    )


def _apply(engine, request, *, policy=POLICY, constraints=None):
    plan = engine.plan(request, policy=policy)
    if constraints is None:
        constraints = PlacementConstraints((request.write_scope,))
    return engine.materialize(plan, policy=policy, constraints=constraints)


def _diagnostics(result):
    return {d.code for d in (*result.diagnostics, *(d for row in result.placements for d in row.diagnostics))}


def test_normal_preserves_data_and_verifies_existing_bytes(files):
    base, original, store, inputs = files
    target = base / "workspace"
    (target / "data").mkdir(parents=True)
    (target / "data/a").write_bytes(b"a")
    (target / "data/b").write_bytes(b"x")
    extra = target / "data/extra"
    extra.write_bytes(b"external")
    inode = (target / "data/a").stat().st_ino

    engine = PlacementEngine(store)
    request = _request(target, inputs)
    plan = engine.plan(request, policy=POLICY)
    assert [row.action for row in plan.placements] == [
        PlacementAction.KEEP, PlacementAction.KEEP, PlacementAction.INSTALL,
    ]
    assert plan.placements[2].additional_bytes == 1
    result = engine.materialize(plan, policy=POLICY, constraints=PlacementConstraints((request.write_scope,)))
    assert not result.complete
    assert [row.action for row in result.placements] == [
        PlacementAction.KEEP, PlacementAction.CONFLICT, PlacementAction.INSTALL,
    ]
    assert _diagnostics(result) == {ErrorCode.CONTENT_MISMATCH}
    assert (target / "data/a").stat().st_ino == inode
    assert (target / "data/b").read_bytes() == b"x"
    assert extra.read_bytes() == b"external"
    (target / "data/c").write_bytes(b"new")
    assert (original / "c").read_bytes() == b"c"


def test_exact_publishes_selected_inputs_and_separate_versions(files):
    base, original, store, (a, b, c) = files
    engine = PlacementEngine(store)
    first = base / "new" / "nested" / "v1"
    old = _request(first, (a, c), exact=True)
    assert _apply(engine, old).complete
    assert {path.relative_to(first).as_posix() for path in first.rglob("*")} == {"data", "data/a", "data/c"}
    assert sorted(path.name for path in original.iterdir()) == ["a", "b", "c"]
    changed = replace(a, content=store.add(original / "a-v2", b"revised"))
    second = base / "v2"
    second.mkdir()
    assert _apply(engine, _request(second, (changed, b), exact=True)).complete
    assert (first / a.path).read_bytes() == b"a"
    assert (second / a.path).read_bytes() == b"revised"
    assert not _apply(engine, _request(first, (changed, b), exact=True)).complete


def test_exact_target_requires_dedicated_provenance_and_exact_entries(files):
    base, _, store, (a, _, c) = files
    target = base / "exact"
    (target / "data").mkdir(parents=True)
    (target / a.path).write_bytes(b"a")
    (target / c.path).write_bytes(b"c")
    engine = PlacementEngine(store)
    request = _request(target, (a, c), exact=True)
    assert ErrorCode.PATH_CONFLICT in _diagnostics(_apply(engine, request))
    for item in (a, c):
        (target / item.path).unlink()
    (target / "data").rmdir()
    assert _apply(engine, request).complete
    fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY)
    try:
        if placement._exact_xattr(fd) is None:
            pytest.skip("filesystem has no extended attributes")
    finally:
        os.close(fd)
    assert [row.action for row in _apply(engine, request).placements] == [PlacementAction.KEEP] * 2
    (target / "data/foreign").mkdir()
    assert ErrorCode.PATH_CONFLICT in _diagnostics(_apply(engine, request))
    (target / "data/foreign").rmdir()
    (target / a.path).write_bytes(b"x")
    assert ErrorCode.CONTENT_MISMATCH in _diagnostics(_apply(engine, request))
    assert (target / a.path).read_bytes() == b"x"


def test_no_xattr_allows_new_exact_but_rejects_later_reuse(files, monkeypatch):
    base, _, store, (a, _, _) = files
    monkeypatch.setattr(placement, "_exact_xattr", lambda directory, value=None: None)
    engine = PlacementEngine(store)
    request = _request(base / "exact", (a,), exact=True)
    assert _apply(engine, request).complete
    assert ErrorCode.PATH_CONFLICT in _diagnostics(_apply(engine, request))
    assert (request.target / a.path).read_bytes() == b"a"


def test_exact_keeps_empty_target_private_when_verification_fails(files):
    base, original, store, (a, b, _) = files
    target = base / "exact"
    target.mkdir()
    (original / "b").write_bytes(b"x")
    request = _request(target, (a, b), exact=True)
    result = _apply(PlacementEngine(store), request)
    assert not result.complete
    assert ErrorCode.CONTENT_MISMATCH in _diagnostics(result)
    assert all(row.action is PlacementAction.UNAVAILABLE for row in result.placements)
    assert list(target.iterdir()) == []
    assert list(base.glob(".mona-stage-*")) == []


def test_exact_interruption_can_restart_without_publishing_a_subset(files, monkeypatch):
    base, _, store, (a, b, _) = files
    stage_choice = placement._stage_choice

    def interrupt(choice, expected, directory, name):
        if name == "b":
            raise KeyboardInterrupt()
        return stage_choice(choice, expected, directory, name)

    target = base / "not-created" / "exact"
    request = _request(target, (a, b), exact=True)
    engine = PlacementEngine(store)
    with monkeypatch.context() as patch:
        patch.setattr(placement, "_stage_choice", interrupt)
        with pytest.raises(KeyboardInterrupt):
            _apply(engine, request)
    assert not target.parent.exists()
    assert list(base.glob(".mona-stage-*")) == []
    assert _apply(engine, request).complete
    assert {path.name for path in (target / "data").iterdir()} == {"a", "b"}


def test_normal_recovers_owned_publication_after_interruption(files, monkeypatch):
    base, _, store, (a, b, _) = files
    target = base / "workspace"
    workspace = WorkspaceEngine()
    engine = PlacementEngine(store, workspace=workspace)
    def interrupt(*args):
        raise KeyboardInterrupt()

    with monkeypatch.context() as patch:
        patch.setattr("mona.storage.workspace._WorkspacePlacementBatch.record_placement", interrupt)
        with pytest.raises(KeyboardInterrupt):
            _apply(engine, _request(target, (a, b)))
    assert (target / a.path).read_bytes() == b"a"
    assert not (target / b.path).exists()
    assert _apply(engine, _request(target, (a, b))).complete
    state = workspace.state(target)
    assert {row.input_id: row.ownership for row in state.entries} == {"a": Ownership.MONA, "b": Ownership.MONA}


def test_existing_hardlink_does_not_count_as_independent_placement(files):
    base, original, store, (a, _, _) = files
    target = base / "workspace"
    (target / "data").mkdir(parents=True)
    os.link(original / "a", target / a.path)
    engine = PlacementEngine(store)
    result = _apply(engine, _request(target, (a,), method=None))
    assert not result.complete
    assert ErrorCode.PATH_CONFLICT in _diagnostics(result)
    explicit = _request(base / "hardlink", (a,), method=PlacementMethod.HARDLINK)
    assert ErrorCode.PRIVACY_RESTRICTION in _diagnostics(_apply(engine, explicit, policy=POLICY))
    assert not explicit.target.exists()


def test_writable_filesystem_is_not_trusted_for_symlink_despite_file_mode(files):
    base, original, store, (a, _, _) = files
    store.add(original / "read-only-mode", b"a", tier=StorageTier.SHARED_POOL, trusted=True)
    (original / "read-only-mode").chmod(0o444)
    engine = PlacementEngine(store)
    request = _request(base / "output", (a,), method=PlacementMethod.SYMLINK)
    assert ErrorCode.POOL_UNTRUSTED in _diagnostics(_apply(engine, request))
    assert not request.target.exists()


def test_auto_fallback_copy_and_no_copy_ceiling(files, monkeypatch):
    base, original, store, (a, _, _) = files

    def unavailable(*args):
        raise OSError(errno.EOPNOTSUPP, "Clone unavailable")

    monkeypatch.setattr(placement, "_clone", unavailable)
    engine = PlacementEngine(store)
    request = _request(base / "auto", (a,), method=None)
    plan = engine.plan(request, policy=POLICY)
    assert plan.placements[0].additional_bytes == 1
    assert plan.placements[0].method is PlacementMethod.REFLINK
    for target, policy, cap, error in (
        ("no-copy", replace(POLICY, allow_copy=False), None, ErrorCode.COPY_DISABLED),
        ("physical-cap", POLICY, 0, ErrorCode.BUDGET_EXCEEDED),
    ):
        restricted = replace(request, target=base / target)
        constraints = PlacementConstraints((restricted.write_scope,), max_additional_storage_bytes=cap)
        result = _apply(engine, restricted, policy=policy, constraints=constraints)
        assert not result.complete
        assert error in _diagnostics(result)
        assert not (restricted.target / a.path).exists()

    result = _apply(engine, request)
    assert result.complete and result.placements[0].method is PlacementMethod.COPY
    assert result.placements[0].additional_bytes == 1
    (request.target / a.path).write_bytes(b"modified")
    assert (original / "a").read_bytes() == b"a"


def test_real_filesystem_reflink_or_copy_fallback_preserves_cached_object(files):
    base, _, _, (template, _, _) = files
    payload = b"immutable cache payload" * 256
    content = Content.from_bytes(payload)
    cache = PrivateCache(base / "placement-cache")
    with cache.writer(StoreQuery(template.id, content)) as writer:
        writer.staging_path.write_bytes(payload)
        source = writer.commit(content).path
    original = source.stat()
    item = replace(template, content=content)
    engine = StorageService(cache=cache).materializer
    request = _request(base / "cow", (item,), method=PlacementMethod.REFLINK)
    no_copy = replace(POLICY, allow_copy=False)

    result = _apply(engine, request, policy=no_copy)
    if result.complete:
        assert result.placements[0].method is PlacementMethod.REFLINK
        assert result.placements[0].additional_bytes == 0
        destination = request.target / item.path
    else:
        assert ErrorCode.IO_ERROR in _diagnostics(result)
        assert not (request.target / item.path).exists()
        automatic = replace(request, target=base / "auto", requested_method=None)
        allowed = _apply(engine, automatic)
        assert allowed.complete and allowed.placements[0].method is PlacementMethod.COPY
        assert allowed.placements[0].additional_bytes == len(payload)
        destination = automatic.target / item.path

        restricted = replace(automatic, target=base / "no-copy")
        denied = _apply(engine, restricted, policy=no_copy)
        assert not denied.complete and ErrorCode.COPY_DISABLED in _diagnostics(denied)
        assert not (restricted.target / item.path).exists()

    assert destination.read_bytes() == payload
    assert not os.path.samestat(destination.stat(), original)
    destination.write_bytes(b"changed")
    assert source.read_bytes() == payload
    final = source.stat()
    assert os.path.samestat(final, original)
    assert (final.st_size, final.st_mtime_ns, final.st_ctime_ns, final.st_nlink) == (
        original.st_size, original.st_mtime_ns, original.st_ctime_ns, original.st_nlink,
    )


def test_strict_and_normal_temp_caps_account_for_distinct_lifetimes(files):
    base, _, store, (a, b, _) = files
    engine = PlacementEngine(store)
    for exact in (False, True):
        target = base / str(exact)
        request = _request(target, (a, b), exact=exact)
        constraints = PlacementConstraints((request.write_scope,), max_temporary_bytes=1)
        result = _apply(engine, request, constraints=constraints)
        assert result.complete is not exact
        if exact:
            assert ErrorCode.BUDGET_EXCEEDED in _diagnostics(result)
            assert not target.exists()


def test_known_approval_scope_and_metadata_conflicts_prevent_writes(files):
    base, _, store, (a, b, _) = files
    engine = PlacementEngine(store)
    undisclosed = base / "undisclosed"
    request = _request(undisclosed, (a, b))
    denied = PlacementConstraints((WriteScope(undisclosed, (a.path,)),))
    assert ErrorCode.APPROVAL_MISMATCH in _diagnostics(_apply(engine, request, constraints=denied))
    assert not undisclosed.exists()
    project = ProjectFiles(base, snapshot="custom.mona.json")
    (base / project.snapshot).write_bytes(b"private")
    for destination in (project.snapshot, f"{project.snapshot}/input"):
        request = _request(base, (replace(a, path=destination),), project=project)
        assert ErrorCode.INVALID_PATH in _diagnostics(engine.plan(request, policy=POLICY))
        assert (base / project.snapshot).read_bytes() == b"private"


def test_relative_symlink_ancestor_does_not_redirect_writes(files):
    base, original, store, (a, b, _) = files
    target = base / "workspace"
    target.mkdir()
    (target / "data").symlink_to(original, target_is_directory=True)
    engine = PlacementEngine(store)
    request = _request(target, (a, replace(b, path="data/new/b")))
    assert not _apply(engine, request).complete
    assert not (original / "new").exists()
    assert sorted(path.name for path in original.iterdir()) == ["a", "b", "c"]


def test_explicit_stage_scope_requires_an_approved_staging_directory(files, monkeypatch):
    base, _, store, (a, _, _) = files
    target = base / "target"
    request = _request(target, (a,), exact=True)
    allowed = base / "scratch"
    seen = []
    original = placement._private_stage

    def record_parent(parent):
        seen.append(os.fstat(parent).st_ino)
        return original(parent)

    monkeypatch.setattr(placement, "_private_stage", record_parent)
    engine = PlacementEngine(store)
    bad = WriteScope(base, ("scratch",), purpose=WritePurpose.STAGING)
    assert ErrorCode.APPROVAL_MISMATCH in _diagnostics(
        _apply(engine, request, constraints=PlacementConstraints((request.write_scope, bad)))
    )
    assert not target.exists()
    good = replace(bad, recursive=True)
    result = _apply(engine, request, constraints=PlacementConstraints((request.write_scope, good)))
    assert result.complete
    assert seen == [allowed.stat().st_ino]
    assert list(allowed.iterdir()) == []


def test_registered_reference_is_explicit_and_does_not_place_local_link(files):
    base, original, store, (a, _, _) = files
    engine = PlacementEngine(store)
    request = _request(base / "reference", (a,), method=PlacementMethod.REGISTERED)
    result = _apply(engine, request, policy=replace(POLICY, allow_copy=False))
    assert result.complete
    assert result.placements[0].method is PlacementMethod.REGISTERED
    assert result.placements[0].location.path == original / "a"
    assert result.placements[0].additional_bytes == 0
    assert not request.target.exists()
    exact = replace(request, mode=PlacementMode.STRICT)
    assert ErrorCode.INVALID_ARGUMENT in _diagnostics(_apply(engine, exact))


def test_exact_empty_selection_has_no_authorized_writes(files):
    base, _, store, _ = files
    engine = PlacementEngine(store)
    request = _request(base / "missing", (), exact=True)
    assert ErrorCode.APPROVAL_MISMATCH in _diagnostics(_apply(engine, request))
    assert not request.target.exists()
    target = base / "empty"
    target.mkdir()
    assert _apply(engine, replace(request, target=target)).complete
    assert list(target.iterdir()) == []


def test_real_cross_filesystem_placement_chooses_copy(files):
    base, _, store, (a, _, _) = files
    configured = os.environ.get("MONA_TEST_CROSS_FS_DIR")
    source = Path(configured) if configured is not None else Path("/dev/shm")
    if not source.is_dir() or source.stat().st_dev == base.stat().st_dev:
        message = "cross-filesystem placement requires a writable directory on a different device"
        if configured is not None:
            pytest.fail(message)
        pytest.skip(message)
    import tempfile

    with tempfile.TemporaryDirectory(dir=source) as directory:
        other = Path(directory) / "other"
        item = replace(a, content=store.add(other, b"cross filesystem"))
        request = _request(base / "cross-fs", (item,), method=None)
        engine = PlacementEngine(store)
        assert engine.plan(request, policy=POLICY).placements[0].method is PlacementMethod.COPY
        result = _apply(engine, request)
        assert result.complete and result.placements[0].method is PlacementMethod.COPY
        assert (request.target / item.path).read_bytes() == b"cross filesystem"



def test_reflink_success_path_uses_independent_inode_when_platform_clone_is_available(files, monkeypatch):
    base, original, store, (a, _, _) = files

    def emulate_platform_clone(source, parent, name):
        # Emulate a kernel-created node without relying on the backing filesystem.
        data = os.pread(source, os.fstat(source).st_size, 0)
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
        with os.fdopen(fd, "wb") as file:
            file.write(data)

    monkeypatch.setattr(placement, "_clone", emulate_platform_clone)
    target = base / "clone"
    request = _request(target, (a,), method=None)
    exact = PlacementConstraints((request.write_scope,), max_additional_storage_bytes=0, max_temporary_bytes=0)
    result = _apply(PlacementEngine(store), request, policy=replace(POLICY, allow_copy=False), constraints=exact)
    assert result.complete and result.placements[0].method is PlacementMethod.REFLINK
    assert result.placements[0].additional_bytes == 0
    assert (target / a.path).stat().st_ino != (original / "a").stat().st_ino
    (target / a.path).write_bytes(b"changed")
    assert (original / "a").read_bytes() == b"a"


def test_symlink_selection_requires_trust_and_readonly_mount_evidence(files, monkeypatch):
    base, original, store, (a, _, _) = files
    pool_file = original / "pool"
    store.add(pool_file, b"a", tier=StorageTier.SHARED_POOL, trusted=True)
    pool_identity = pool_file.stat()
    # Model the mount capability and trusted ancestors. The real tmpfs is writable.
    patch_access = os.access
    monkeypatch.setattr(placement, "_readonly", lambda fd: os.path.samestat(os.fstat(fd), pool_identity))

    def access(path, flags, **kwargs):
        if path == "." and flags == os.W_OK | os.X_OK and kwargs.get("dir_fd") is not None:
            return False
        return patch_access(path, flags, **kwargs)

    monkeypatch.setattr(placement.os, "access", access)
    target = base / "links"
    request = _request(target, (a,), method=PlacementMethod.SYMLINK)
    engine = PlacementEngine(store)
    result = _apply(engine, request, policy=replace(POLICY, allow_copy=False))
    assert result.complete and result.placements[0].method is PlacementMethod.SYMLINK
    assert (target / a.path).is_symlink() and (target / a.path).read_bytes() == b"a"
    assert _apply(engine, request).placements[0].action is PlacementAction.KEEP
    (target / a.path).unlink()
    (target / a.path).write_bytes(b"independent replacement")
    assert pool_file.read_bytes() == b"a"


def test_storage_lookup_occurs_outside_current_project_locks(files, monkeypatch):
    base, _, store, (a, _, _) = files
    project = ProjectFiles(base)
    lookup = store.find

    def lookup_under_shared_lock(queries, *, policy):
        with placement._nearest(base) as (project_fd, _):
            fcntl.flock(project_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return lookup(queries, policy=policy)

    monkeypatch.setattr(store, "find", lookup_under_shared_lock)
    engine = PlacementEngine(store, workspace=WorkspaceEngine())
    assert _apply(engine, _request(base, (a,), project=project)).complete
    assert _apply(engine, _request(base / "exact", (a,), exact=True, project=project)).complete


def test_explicit_restore_released_input_preserves_unknown_ownership(files):
    base, _, store, (a, _, _) = files
    target = base / "workspace"
    (target / "data").mkdir(parents=True)
    (target / a.path).write_bytes(b"a")
    released = WorkspaceEntry(a.id, a.path, Availability.MISSING, Verification.NOT_CHECKED, released=True)
    write_state(target, WorkspaceState(entries=(released,)))
    workspace = WorkspaceEngine()
    engine = PlacementEngine(store, workspace=workspace)
    request = _request(target, (a,))
    assert _apply(engine, request).placements[0].action is PlacementAction.SKIP_RELEASED
    assert workspace.state(target).entries[0].released
    assert _apply(engine, replace(request, restore_released=True)).complete
    entry = workspace.state(target).entries[0]
    assert not entry.released
    assert entry.ownership is Ownership.UNKNOWN


def test_exact_explicit_staging_cannot_make_an_incomplete_target_visible(files):
    base, _, store, (a, _, _) = files
    target = base / "missing" / "target"
    request = _request(target, (a,), exact=True)
    stage = WriteScope(base, ("missing/stage",), recursive=True, purpose=WritePurpose.STAGING)
    constraints = PlacementConstraints((request.write_scope, stage))
    result = _apply(PlacementEngine(store), request, constraints=constraints)
    assert ErrorCode.APPROVAL_MISMATCH in _diagnostics(result)
    assert not target.parent.exists()


def test_conflicting_publication_leaves_capacity_for_next_input(files, monkeypatch):
    base, _, store, (a, b, _) = files
    target = base / "workspace"
    workspace = WorkspaceEngine()
    engine = PlacementEngine(store, workspace=workspace)
    publish = placement._publish_file

    def create_race(source, old, parent, new):
        if new == "a":
            (target / a.path).write_bytes(b"outside write")
        return publish(source, old, parent, new)

    monkeypatch.setattr(placement, "_publish_file", create_race)
    request = _request(target, (a, b))
    constraints = PlacementConstraints((request.write_scope,), max_additional_storage_bytes=1)
    result = _apply(engine, request, constraints=constraints)
    assert not result.complete
    assert [row.action for row in result.placements] == [PlacementAction.CONFLICT, PlacementAction.INSTALL]
    assert (target / a.path).read_bytes() == b"outside write"
    assert (target / b.path).read_bytes() == b"b"
    assert [(entry.input_id, entry.ownership) for entry in workspace.state(target).entries] == [
        (b.id, Ownership.MONA),
    ]


def test_empty_exact_target_preserves_owner_group_mode_and_attributes(files):
    base, _, store, (a, _, _) = files
    target = base / "shared"
    target.mkdir()
    target.chmod(0o2770)
    original = target.stat()
    stored_attribute = False
    if hasattr(os, "setxattr"):
        try:
            os.setxattr(target, "user.placement-test", b"original metadata")
            stored_attribute = True
        except OSError as error:
            if error.errno not in {errno.ENOTSUP, errno.EOPNOTSUPP}:
                raise
    result = _apply(PlacementEngine(store), _request(target, (a,), exact=True))
    assert result.complete
    after = target.stat()
    assert (after.st_uid, after.st_gid, after.st_mode) == (original.st_uid, original.st_gid, original.st_mode)
    if stored_attribute:
        assert os.getxattr(target, "user.placement-test") == b"original metadata"
    assert (target / a.path).read_bytes() == b"a"


def test_exact_target_has_no_public_stage_when_ownership_cannot_be_preserved(files, monkeypatch):
    base, _, store, (a, _, _) = files
    target = base / "shared"
    target.mkdir()
    inode = target.stat().st_ino

    def deny_permissions(*args):
        raise PermissionError(errno.EPERM, "metadata cannot be preserved")

    monkeypatch.setattr(placement, "_preserve_empty_root", deny_permissions)
    request = _request(target, (a,), exact=True)
    result = _apply(PlacementEngine(store), request)
    assert ErrorCode.PERMISSION_DENIED in _diagnostics(result)
    assert result.placements[0].action is PlacementAction.UNAVAILABLE
    assert target.stat().st_ino == inode
    assert list(target.iterdir()) == []
    assert list(base.glob(".mona-stage-*")) == []


def test_unavailable_exclusive_rename_never_falls_back_to_a_hardlink(files, monkeypatch):
    base, _, store, (a, _, _) = files
    target = base / "workspace"
    workspace = WorkspaceEngine()
    engine = PlacementEngine(store, workspace=workspace)

    def unsupported(*args):
        raise OSError(errno.ENOSYS, "No exclusive rename")

    request = _request(target, (a,))
    with monkeypatch.context() as patch:
        patch.setattr(placement, "_rename_noreplace", unsupported)
        result = _apply(engine, request)
        assert not result.complete and ErrorCode.IO_ERROR in _diagnostics(result)
        assert not (target / a.path).exists()
        assert list(target.rglob(".mona-stage-*")) == []
    assert _apply(engine, request).complete


def test_strict_publication_can_restart_after_process_is_killed(files):
    import signal
    import subprocess
    import sys

    base, _, store, (a, b, _) = files
    target = base / "interrupted" / "analysis"
    runner = """
import os
import runpy
import signal
import sys
from pathlib import Path

from mona.storage import placement
from mona.storage.cache import PrivateCache

fixtures = runpy.run_path(sys.argv[1])
base = Path(sys.argv[2])
store = fixtures["LocalStore"]()
items = []
for name in ("a", "b"):
    source = base / "original" / name
    pin = fixtures["Content"].from_bytes(name.encode())
    store.locations[pin] = [
        fixtures["LocatedContent"](
            source, fixtures["StorageTier"].REGISTERED, fixtures["LookupStatus"].VERIFIED_RECORD, pin,
        ),
    ]
    items.append(fixtures["LogicalInput"](name, f"data/{name}", (fixtures["SOURCE"],), pin))
stage_choice = placement._stage_choice
def kill_after_first(choice, expected, directory, name):
    if name == "b":
        os.kill(os.getpid(), signal.SIGKILL)
    return stage_choice(choice, expected, directory, name)
placement._stage_choice = kill_after_first
request = fixtures["_request"](base / "interrupted" / "analysis", items, exact=True)
fixtures["_apply"](fixtures["PlacementEngine"](store), request)
"""
    src = Path(placement.__file__).resolve().parents[2]
    env = {**os.environ, "PYTHONPATH": str(src)}
    result = subprocess.run(
        [sys.executable, "-c", runner, str(Path(__file__).resolve()), str(base)], env=env, check=False,
    )
    assert result.returncode == -signal.SIGKILL
    assert not target.parent.exists()
    private_stages = list(base.glob(".mona-stage-*"))
    assert len(private_stages) == 1 and private_stages[0].stat().st_mode & 0o777 == 0o700
    request = _request(target, (a, b), exact=True)
    assert _apply(PlacementEngine(store), request).complete
    assert {path.name for path in (target / "data").iterdir()} == {"a", "b"}
