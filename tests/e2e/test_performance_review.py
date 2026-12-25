"""Regressions for scoped staging and indexed, single-pass execution."""

from collections import Counter

from test_storage import _fixed, _new_remote, _ok

from mona.contracts.storage import (
    LocatedContent,
    LookupStatus,
    PoolUpdate,
    SharedPoolSpec,
    StorageTier,
)
from mona.core.models import Content
from mona.core.snapshot import read_snapshot
from mona.storage import cache, placement, pools
from mona.storage.service import StorageService
from mona.storage.transfer import TransferEngine


def test_copy_uses_private_staging_only_when_a_transfer_is_needed(tmp_path, mona_cli, mona_origin):
    body = b"archival bytes"
    seed, warm = (tmp_path / name for name in ("seed", "warm"))
    for project in (seed, warm):
        _new_remote(mona_cli, mona_origin, project, "sample", body)
    _ok(mona_cli, "--project", seed, "sync", "--method", "copy")
    stages = set(tmp_path.glob(".mona-stage-*"))
    assert len(stages) == 1

    _ok(mona_cli, "--project", warm, "sync", "--method", "copy")
    assert mona_origin.body_calls == {"/sample": 1}
    assert set(tmp_path.glob(".mona-stage-*")) == stages
    (warm / "sample").unlink()

    empty = StorageService(
        cache=cache.PrivateCache(tmp_path / "empty-cache"),
        transfer=TransferEngine(retries=0, body_opener=mona_origin.open_body),
    )
    _ok(mona_cli, "--project", warm, "sync", "--method", "copy", storage=empty)
    new_stage, = set(tmp_path.glob(".mona-stage-*")) - stages
    assert new_stage.stat().st_mode & 0o777 == 0o700
    assert mona_origin.body_calls == {"/sample": 2}
    assert (warm / "sample").read_bytes() == body


def test_implicit_sync_hashes_once_per_local_use_and_reuses_one_pin(tmp_path, mona_cli, mona_origin, monkeypatch):
    body = b"content with two independent destinations"
    seed, warm = (tmp_path / name for name in ("seed", "warm"))
    pin = _new_remote(mona_cli, mona_origin, seed, "sample", body)
    _new_remote(mona_cli, mona_origin, warm, "sample", body)
    _ok(mona_cli, "--project", warm, "add", mona_origin.url + "/sample",
        "--key", "companion", "--output", "companion", "--sha256", pin.sha256)

    counts = Counter()
    cache_measure = cache._measure_at
    place_measure = placement._measure
    verify = StorageService.verify

    def measure_cache(parent, name, **options):
        result = cache_measure(parent, name, **options)
        counts["object" if name == pin.sha256 else "stage"] += 1
        return result

    def measure_placement(source, expected, output=None):
        counts["checked_copy" if output is not None else "keep"] += 1
        return place_measure(source, expected, output)

    def verify_location(self, location, *, expected):
        counts["pre_read"] += 1
        return verify(self, location, expected=expected)

    monkeypatch.setattr(cache, "_measure_at", measure_cache)
    monkeypatch.setattr(placement, "_measure", measure_placement)
    monkeypatch.setattr(StorageService, "verify", verify_location)

    _ok(mona_cli, "--project", seed, "sync", "--method", "copy")
    assert counts == {"stage": 1, "checked_copy": 1}
    assert mona_origin.metadata_calls == {("HEAD", mona_origin.url + "/sample"): 1}
    counts.clear()
    _ok(mona_cli, "--project", warm, "sync", "--method", "copy")
    assert mona_origin.metadata_calls == {("HEAD", mona_origin.url + "/sample"): 2}
    assert mona_origin.body_calls == {"/sample": 1}
    assert counts == {"checked_copy": 2}
    assert (warm / "sample").read_bytes() == (warm / "companion").read_bytes() == body
    assert not (warm / "sample").samefile(warm / "companion")
    assert {item.content for item in read_snapshot(warm / "inputs.mona.json").inputs} == {pin}

    counts.clear()
    _ok(mona_cli, "--project", warm, "sync", "--method", "copy")
    assert counts == {"keep": 2}
    (warm / "sample").write_bytes(b"!" * len(body))
    code, report = mona_cli("--project", warm, "verify")
    assert code != 0
    assert any(note["code"] == "content_mismatch" for note in report["diagnostics"])


def test_same_size_cache_replacement_during_checked_copy_falls_back_to_transfer(
    tmp_path, mona_cli, mona_origin, monkeypatch,
):
    body = b"original cache data"
    seed, warm = (tmp_path / name for name in ("seed", "warm"))
    pin = _new_remote(mona_cli, mona_origin, seed, "original", body)
    _ok(mona_cli, "--project", seed, "sync", "--method", "copy")
    _new_remote(mona_cli, mona_origin, warm, "recovery", body)
    obj = mona_cli.cache.object_path(pin)
    other = obj.with_name("replacement")
    other.write_bytes(b"!" * len(body))
    stage_choice = placement._stage_choice

    def replace_during_copy(choice, *args, **kwargs):
        if choice.location.path == obj and other.exists():
            other.replace(obj)
        return stage_choice(choice, *args, **kwargs)

    monkeypatch.setattr(placement, "_stage_choice", replace_during_copy)
    _ok(mona_cli, "--project", warm, "sync", "--method", "copy")
    assert mona_origin.body_calls == {"/original": 1, "/recovery": 1}
    assert (warm / "recovery").read_bytes() == obj.read_bytes() == body
    assert read_snapshot(warm / "inputs.mona.json").inputs[0].content == pin


def test_pool_index_access_is_batched_and_independent_of_unrelated_entries(
    tmp_path, mona_cli, mona_origin, monkeypatch,
):
    wanted = {name: name.encode() for name in ("alpha", "beta", "gamma")}
    project = tmp_path / "project"
    project.mkdir()
    _fixed(project, mona_origin, wanted)
    directory = tmp_path / "pool"
    directory.mkdir()
    spec = SharedPoolSpec("research", directory, directory / "index")
    operator = pools.StaticSharedPoolAdmin()

    def register(files):
        entries = []
        for name, body in files.items():
            path = directory / name
            path.write_bytes(body)
            entries.append(LocatedContent(
                path, StorageTier.REGISTERED, LookupStatus.NEEDS_VERIFICATION, Content.from_bytes(body),
            ))
        operator.apply_update(operator.plan_update(PoolUpdate(spec, tuple(entries))))

    counters = Counter()
    open_database = pools._read_database
    find_content = pools.StaticSharedPool._lookup
    lookup_cache = cache.PrivateCache._lookup
    measure = placement._measure

    def opened(*args, **kwargs):
        counters["index_open"] += 1
        return open_database(*args, **kwargs)

    def found(*args, **kwargs):
        counters["lookup"] += 1
        return find_content(*args, **kwargs)

    def cached(*args, **kwargs):
        counters["cache_lookup"] += 1
        return lookup_cache(*args, **kwargs)

    def read(*args, **kwargs):
        counters["checked_copy"] += 1
        return measure(*args, **kwargs)

    def no_pre_read(*args, **kwargs):
        raise AssertionError("Placement must verify the pool bytes while copying")

    register(wanted)
    for scale in (0, 128):
        if scale:
            register({f"other-{i}": str(i).encode() for i in range(scale)})
        with monkeypatch.context() as scoped:
            scoped.setattr(pools, "_read_database", opened)
            scoped.setattr(pools.StaticSharedPool, "_lookup", found)
            scoped.setattr(cache.PrivateCache, "_lookup", cached)
            scoped.setattr(pools, "verify_scoped_file", no_pre_read)
            scoped.setattr(placement, "_measure", read)
            counters.clear()
            _ok(mona_cli, "--project", project, "plan", "--offline", pools=(spec,))
            assert counters == {"index_open": 1, "lookup": 3, "cache_lookup": 3}
            counters.clear()
            _ok(mona_cli, "--project", project, "sync", "--method", "copy", "--offline", pools=(spec,))
            assert counters == {"index_open": 2, "lookup": 6, "cache_lookup": 3, "checked_copy": 3}
        for name, body in wanted.items():
            path = project / name
            assert path.read_bytes() == body
            path.unlink()
    assert not mona_origin.metadata_calls
    assert not mona_origin.body_calls



def test_cache_object_replaced_after_publication_cannot_establish_a_pin(tmp_path, mona_cli, mona_origin, monkeypatch):
    body = b"bytes streamed and accepted"
    project = tmp_path / "project"
    pin = _new_remote(mona_cli, mona_origin, project, "sample", body)
    obj = mona_cli.cache.object_path(pin)
    acquire = StorageService.acquire_into_store

    def replace_after_publication(self, *args, **kwargs):
        result = acquire(self, *args, **kwargs)
        assert obj.read_bytes() == body
        other = obj.with_name("replacement")
        other.write_bytes(b"!" * len(body))
        other.replace(obj)
        return result

    with monkeypatch.context() as fault:
        fault.setattr(StorageService, "acquire_into_store", replace_after_publication)
        code, report = mona_cli("--project", project, "sync", "--method", "copy")
    assert code != 0
    assert any(note["code"] == "cache_corrupt" for note in report["diagnostics"])
    assert not (project / "sample").exists()
    assert not (project / "inputs.mona.json").exists()
    _ok(mona_cli, "--project", project, "sync", "--method", "copy")
    assert (project / "sample").read_bytes() == body
