import os
import sqlite3
import stat
from contextlib import closing, contextmanager

import pytest

from mona.contracts.diagnostics import ErrorCode, OperationError
from mona.contracts.storage import (
    LocatedContent,
    LookupStatus,
    PoolUpdate,
    SharedPool,
    SharedPoolAdmin,
    SharedPoolSpec,
    StorageTier,
    StoreQuery,
)
from mona.core.canonical import ValidationError
from mona.core.models import Content
from mona.core.state import Availability, Verification
from mona.storage import pools
from mona.storage.pools import StaticSharedPool, StaticSharedPoolAdmin


def _addition(path, content):
    return LocatedContent(
        path, StorageTier.REGISTERED, LookupStatus.NEEDS_VERIFICATION, content
    )


def _pool(tmp_path, name="lab"):
    root = tmp_path / name
    root.mkdir()
    return SharedPoolSpec(name, root, root / "active-index", trusted_readonly=True)


def _database(spec):
    active = pools._active(spec)
    return pools._generations(spec) / active.generation / pools._DATABASE


def _tree(root):
    paths = (root, *sorted(root.rglob("*")))
    return [
        (
            path.relative_to(root),
            info.st_mode,
            info.st_ino,
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
        )
        for path in paths
        if (info := path.lstat())
    ]


def test_pool_create_update_and_rebuild_keep_authorized_file_roster(tmp_path):
    spec = _pool(tmp_path)
    admin = StaticSharedPoolAdmin()
    reader = StaticSharedPool(spec)
    assert isinstance(admin, SharedPoolAdmin)
    assert isinstance(reader, SharedPool)
    requested = spec.root / "reference.fa"
    requested.write_bytes(b"reference")
    hidden = spec.root / "unpublished.fa"
    hidden.write_bytes(b"unpublished")
    content, private = (
        Content.from_bytes(b"reference"),
        Content.from_bytes(b"unpublished"),
    )
    initial = admin.plan_update(PoolUpdate(spec, (_addition(requested, content),)))
    assert initial.expected_index_id is None and not initial.diagnostics
    assert not spec.index_path.exists()
    index_id = admin.apply_update(initial)
    queries = (StoreQuery("published", content), StoreQuery("private", private))
    published, unpublished = reader.find(queries)
    (location,) = published.locations
    assert location.path == requested and location.index_id == index_id
    assert location.status is LookupStatus.VERIFIED_RECORD and location.trusted_readonly
    assert not unpublished.locations
    assert admin.verify_index(spec)[0].verification is Verification.VERIFIED
    database = _database(spec)
    database.parent.chmod(0o755)
    database.unlink()
    database.parent.chmod(0o555)
    assert reader.find(queries)[0].diagnostics[0].code is ErrorCode.POOL_UNTRUSTED
    assert admin.rebuild_index(spec) == index_id
    assert reader.find(queries)[0].locations == (location,)
    assert not reader.find(queries)[1].locations
    newer = admin.apply_update(admin.plan_update(PoolUpdate(spec, remove=(content,))))
    assert newer != index_id
    assert admin.rebuild_index(spec) == newer
    assert not reader.find(queries)[0].locations
    assert (
        requested.read_bytes() == b"reference" and hidden.read_bytes() == b"unpublished"
    )
    with pytest.raises(OperationError) as rejected:
        admin.apply_update(initial)
    assert rejected.value.diagnostic.code is ErrorCode.TRANSACTION_CONFLICT


def test_two_independent_pools_and_explicitly_copied_pool_object(tmp_path):
    lab, facility = _pool(tmp_path), _pool(tmp_path, "facility")
    source = tmp_path / "reads.fastq"
    source.write_bytes(b"reads")
    content = Content.from_bytes(b"reads")
    admin = StaticSharedPoolAdmin()
    lab_id = admin.apply_update(
        admin.plan_update(PoolUpdate(lab, (_addition(source, content),)))
    )
    other = facility.root / "local.fa"
    other.write_bytes(b"genome")
    other_content = Content.from_bytes(b"genome")
    facility_id = admin.apply_update(
        admin.plan_update(PoolUpdate(facility, (_addition(other, other_content),)))
    )
    assert lab_id != facility_id
    readers = (StaticSharedPool(lab), StaticSharedPool(facility))
    queries = (StoreQuery("reads", content), StoreQuery("reference", other_content))
    first, second = (reader.find(queries) for reader in readers)
    (result,) = first[0].locations
    assert result.path.is_relative_to(lab.root) and result.path != source
    assert result.path.stat().st_ino != source.stat().st_ino
    source.write_bytes(b"altered")
    assert result.path.read_bytes() == b"reads"
    assert not first[1].locations and not second[0].locations
    assert second[1].locations[0].path == other


def test_read_only_pool_lookup_and_strict_verification_without_writes(tmp_path):
    spec = _pool(tmp_path)
    source = spec.root / "file"
    source.write_bytes(b"sequencing input")
    source.chmod(0o444)
    content = Content.from_bytes(b"sequencing input")
    admin = StaticSharedPoolAdmin()
    admin.apply_update(
        admin.plan_update(PoolUpdate(spec, (_addition(source, content),)))
    )
    files = {
        path: stat.S_IMODE(path.stat().st_mode)
        for path in (spec.root, *spec.root.rglob("*"))
    }
    try:
        for path in files:
            path.chmod(0o555 if path.is_dir() else 0o444)
        if os.geteuid() != 0:
            with pytest.raises(PermissionError):
                os.open(
                    spec.root / "permission-probe",
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                    0o600,
                )
            with pytest.raises(PermissionError):
                os.open(spec.index_path, os.O_WRONLY)
        before = _tree(spec.root)
        pool = StaticSharedPool(spec)
        (location,) = pool.find((StoreQuery("genome", content),))[0].locations
        assert location.status in {
            LookupStatus.VERIFIED_RECORD,
            LookupStatus.NEEDS_VERIFICATION,
        }
        assert (
            pool.verify_location(location, expected=content).verification
            is Verification.VERIFIED
        )
        assert pool.verify((content,))[0].verification is Verification.VERIFIED
        assert admin.verify_index(spec)[0].verification is Verification.VERIFIED
        assert _tree(spec.root) == before
    finally:
        for path, mode in files.items():
            path.chmod(mode)
        for directory in pools._generations(spec).iterdir():
            directory.chmod(0o755)


def test_invalid_pool_addition_does_not_activate_a_new_generation(tmp_path):
    spec = _pool(tmp_path)
    source = spec.root / "input"
    source.write_bytes(b"good")
    content = Content.from_bytes(b"good")
    admin = StaticSharedPoolAdmin()
    initial = admin.apply_update(
        admin.plan_update(PoolUpdate(spec, (_addition(source, content),)))
    )
    invalid = tmp_path / "invalid"
    invalid.write_bytes(b"bad!")
    expected = Content.from_bytes(b"fine")
    plan = admin.plan_update(PoolUpdate(spec, (_addition(invalid, expected),)))
    assert not plan.diagnostics
    with pytest.raises(ValidationError, match="source bytes"):
        admin.apply_update(plan)
    assert pools._active(spec).index_id == initial


def test_pool_guards_against_injected_paths_and_symlink_replacements(tmp_path):
    spec = _pool(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file").write_bytes(b"pool content")
    nested = spec.root / "data"
    nested.mkdir()
    source = nested / "file"
    source.write_bytes(b"pool content")
    content = Content.from_bytes(b"pool content")
    admin = StaticSharedPoolAdmin()
    admin.apply_update(
        admin.plan_update(PoolUpdate(spec, (_addition(source, content),)))
    )
    query = (StoreQuery("content", content),)
    pool = StaticSharedPool(spec)
    source.unlink()
    nested.rmdir()
    nested.symlink_to(outside, target_is_directory=True)
    (location,) = pool.find(query)[0].locations
    assert location.status is LookupStatus.UNAVAILABLE
    assert (
        pool.verify_location(location, expected=content).availability
        is Availability.CONFLICT
    )
    index = _database(spec)
    index.parent.chmod(0o755)
    index.chmod(0o644)
    with closing(sqlite3.connect(index)) as conn, conn:
        conn.execute("UPDATE files SET path=?", ("../outside/file",))
    (lookup,) = pool.find(query)
    assert not lookup.locations
    assert lookup.diagnostics[0].code is ErrorCode.POOL_UNTRUSTED


def test_pool_index_has_bounded_lookup_without_directory_walk_or_body_reads(
    tmp_path, monkeypatch
):
    spec = _pool(tmp_path)
    contents = []
    for number in range(1024):
        source = spec.root / str(number)
        body = str(number).encode()
        source.write_bytes(body)
        contents.append(_addition(source, Content.from_bytes(body)))
    admin = StaticSharedPoolAdmin()
    admin.apply_update(admin.plan_update(PoolUpdate(spec, tuple(contents))))
    database = _database(spec)
    calls = []
    original = pools.scoped_identity

    def count(root, path):
        calls.append(path)
        return original(root, path)

    def forbidden(*args, **kwargs):
        pytest.fail("A compute lookup walked a pool directory or read a Content body")

    monkeypatch.setattr(pools, "scoped_identity", count)
    monkeypatch.setattr(pools, "_measure", forbidden)
    monkeypatch.setattr(pools, "_manifest", forbidden)
    monkeypatch.setattr(pools.os, "scandir", forbidden)
    first, second = StaticSharedPool(spec).find(
        (
            StoreQuery("first", contents[301].content),
            StoreQuery("second", contents[301].content),
        )
    )
    assert first.locations == second.locations
    database_relative = f"{pools._active(spec).generation}/{pools._DATABASE}"
    assert calls == [database_relative, "301", database_relative]
    with closing(
        sqlite3.connect(f"{database.as_uri()}?mode=ro&immutable=1", uri=True)
    ) as conn:
        plan = conn.execute(
            "EXPLAIN QUERY PLAN SELECT path FROM files WHERE content_id=? AND size=?",
            (contents[301].content.id, contents[301].content.size),
        ).fetchall()
    assert "SEARCH" in plan[0][3] and "PRIMARY KEY" in plan[0][3]


def test_pool_refuses_a_linked_ancestor_without_creating_directories(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(real, target_is_directory=True)
    spec = SharedPoolSpec("pool", alias / "data", alias / "indices" / "index")
    admin = StaticSharedPoolAdmin()
    plan = admin.plan_update(PoolUpdate(spec))
    assert plan.diagnostics
    with pytest.raises(OperationError):
        admin.apply_update(plan)
    assert list(real.iterdir()) == []


def test_pool_rejects_a_view_replacing_its_index_table(tmp_path):
    spec = _pool(tmp_path)
    source = spec.root / "file"
    source.write_bytes(b"file")
    content = Content.from_bytes(b"file")
    admin = StaticSharedPoolAdmin()
    admin.apply_update(
        admin.plan_update(PoolUpdate(spec, (_addition(source, content),)))
    )
    database = _database(spec)
    database.chmod(0o644)
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("ALTER TABLE files RENAME TO unexpected")
        conn.execute("CREATE VIEW files AS SELECT * FROM unexpected")
    (lookup,) = StaticSharedPool(spec).find((StoreQuery("file", content),))
    assert not lookup.locations
    assert lookup.diagnostics[0].code is ErrorCode.POOL_UNTRUSTED


def test_pool_rejects_replaced_database_between_open_and_query(tmp_path, monkeypatch):
    spec = _pool(tmp_path)
    source = spec.root / "file"
    source.write_bytes(b"file")
    content = Content.from_bytes(b"file")
    admin = StaticSharedPoolAdmin()
    admin.apply_update(
        admin.plan_update(PoolUpdate(spec, (_addition(source, content),)))
    )
    database = _database(spec)
    backup = database.with_name("previous")
    replacement = database.with_name("replacement")
    replacement.write_bytes(database.read_bytes())
    connect = sqlite3.connect

    def replace_before_connect(*args, **kwargs):
        database.rename(backup)
        replacement.rename(database)
        return connect(*args, **kwargs)

    monkeypatch.setattr(pools.sqlite3, "connect", replace_before_connect)
    (lookup,) = StaticSharedPool(spec).find((StoreQuery("file", content),))
    assert not lookup.locations
    assert lookup.diagnostics[0].code is ErrorCode.POOL_UNTRUSTED



def test_pool_batch_rejects_an_active_generation_changed_during_lookup(tmp_path, monkeypatch):
    spec = _pool(tmp_path)
    data = spec.root / "input"
    data.write_bytes(b"pool bytes")
    pin = Content.from_bytes(b"pool bytes")
    operator = StaticSharedPoolAdmin()
    operator.apply_update(operator.plan_update(PoolUpdate(spec, (_addition(data, pin),))))
    reader = StaticSharedPool(spec)
    candidate, = reader.find((StoreQuery("input", pin),))[0].locations
    remove = operator.plan_update(PoolUpdate(spec, remove=(pin,)))
    database = pools._read_database

    @contextmanager
    def replace_pointer(spec, active):
        with database(spec, active) as conn:
            yield conn
        operator.apply_update(remove)

    with monkeypatch.context() as change:
        change.setattr(pools, "_read_database", replace_pointer)
        assert reader.match_locations((candidate,)) == {}
    assert not reader.find((StoreQuery("input", pin),))[0].locations
    assert data.read_bytes() == b"pool bytes"
