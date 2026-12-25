"""CLI evidence for file protection, reuse, transfer limits and workspace recovery."""

from dataclasses import replace
from shutil import rmtree

import pytest

from mona.contracts.storage import (
    LocatedContent,
    LookupStatus,
    PoolUpdate,
    SharedPoolSpec,
    StorageTier,
    StoreQuery,
)
from mona.core.intent import Intent, Request, write_intent
from mona.core.models import Content, LogicalInput, Source
from mona.core.snapshot import (
    RequestResolution,
    Snapshot,
    read_snapshot,
    write_snapshot,
)
from mona.storage.pools import StaticSharedPoolAdmin


def _ok(run, *args, **kwargs):
    code, result = run(*args, **kwargs)
    assert code == 0, result
    assert result["status"] == "success", result
    return result


def _codes(result):
    return {row["code"] for row in result["diagnostics"]}


def _cache_seed(cache, body):
    pin = Content.from_bytes(body)
    with cache.writer(StoreQuery(pin.id, content=pin)) as writer:
        writer.staging_path.write_bytes(body)
        writer.commit(pin)
    return pin


def _fixed(project, archive, bodies):
    requests = tuple(
        Request(key, "url", url=archive.url + "/" + key, output=key) for key in bodies
    )
    items = tuple(
        LogicalInput(request.key, request.output, (Source("url", url=request.url),), Content.from_bytes(bodies[request.key]))
        for request in requests
    )
    intent = Intent(requests)
    snapshot = Snapshot(
        items, tuple(RequestResolution(request.key, request.fingerprint, (request.key,)) for request in requests),
        intent.fingerprint,
    )
    write_snapshot(project / "inputs.mona.json", snapshot)
    write_intent(project / "mona.toml", intent)
    return snapshot


def _pool(root, body):
    root.mkdir()
    path = root / "pooled"
    path.write_bytes(body)
    path.chmod(0o444)
    pin = Content.from_bytes(body)
    spec = SharedPoolSpec("pool", root, root / "index.json")
    admin = StaticSharedPoolAdmin()
    local = LocatedContent(path, StorageTier.REGISTERED, LookupStatus.NEEDS_VERIFICATION, pin)
    admin.apply_update(admin.plan_update(PoolUpdate(spec, (local,))))
    return spec


def _new_remote(run, archive, root, name, body, *, path=None, with_pin=True):
    _ok(run, "init", root)
    archive.payloads["/" + name] = body
    key = Content.from_bytes(body)
    args = ["--output", path or name, "--key", name]
    if with_pin:
        args.extend(["--sha256", key.sha256])
    _ok(run, "--project", root, "add", archive.url + "/" + name, *args)
    return key


def test_at09_at10_at11_rediscover_release_and_protect_occupied_path(tmp_path, mona_cli, mona_origin):
    project = tmp_path / "study"
    pin = _new_remote(mona_cli, mona_origin, project, "main", b"first archive file")
    _ok(mona_cli, "--project", project, "sync")
    fixed = read_snapshot(project / "inputs.mona.json")
    moved = project / "moved"
    moved.mkdir()
    (project / "main").rename(moved / "different.bin")

    preview = _ok(mona_cli, "--project", project, "rediscover", moved, "--offline")
    assert preview["summary"]["matched_inputs"] == 1
    _ok(mona_cli, "--project", project, "rediscover", moved, "--offline", "--apply")
    _ok(mona_cli, "--project", project, "sync", "--offline", "--no-cache")
    assert (project / "main").read_bytes() == mona_origin.payloads["/main"]
    assert read_snapshot(project / "inputs.mona.json") == fixed
    assert mona_origin.body_calls == {"/main": 1}

    _ok(mona_cli, "--project", project, "release", "main", "--dry-run")
    _ok(mona_cli, "--project", project, "release", "main")
    assert not (project / "main").exists()
    assert read_snapshot(project / "inputs.mona.json") == fixed
    original = b"researcher's existing bytes"
    (project / "taken").write_bytes(original)
    mona_origin.payloads["/extra"] = b"conflicting new bytes"
    _ok(mona_cli, "--project", project, "add", mona_origin.url + "/extra", "--key", "extra", "--output", "taken")
    code, protected = mona_cli("--project", project, "sync")
    assert code != 0, protected
    assert "path_conflict" in _codes(protected)
    assert (project / "taken").read_bytes() == original
    assert (project / "inputs.mona.json").is_file()
    assert not (project / "main").exists()
    assert mona_origin.body_calls == {"/main": 1, "/extra": 1}

    _ok(mona_cli, "--project", project, "remove", "extra")
    (project / "new.local").write_bytes(b"new local file")
    _ok(mona_cli, "--project", project, "add", "new.local", "--key", "new", "--provider", "local")
    _ok(mona_cli, "--project", project, "sync", "--offline")
    assert not (project / "main").exists()
    restored = read_snapshot(project / "inputs.mona.json")
    assert {item.content for item in restored.inputs} >= {pin}


def test_at12_at39_inventory_and_rebuild_local_state(tmp_path, mona_cli, mona_origin):
    project = tmp_path / "study"
    payload = b"preserved outside workspace state"
    _new_remote(mona_cli, mona_origin, project, "file", payload)
    _ok(mona_cli, "--project", project, "sync")
    first = _ok(mona_cli, "inventory", project, "--path", "file")
    second = _ok(mona_cli, "inventory", project, "--path", "file")
    assert first == second
    entry = first["details"]["items"][0]
    assert entry == {"path": "file", **Content.from_bytes(payload).to_dict()}

    snapshot = (project / "inputs.mona.json").read_bytes()
    saved = project / "file"
    before = saved.stat()
    rmtree(project / ".mona")
    rmtree(mona_cli.cache.root / "index")
    _ok(mona_cli, "--project", project, "rebuild", "--verify")
    _ok(mona_cli, "cache", "rebuild")
    _ok(mona_cli, "--project", project, "verify", "--offline")
    after = saved.stat()
    assert (saved.read_bytes(), (project / "inputs.mona.json").read_bytes()) == (payload, snapshot)
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    assert mona_origin.body_calls == {"/file": 1}


def test_at13_at14_at21_cache_reuse_corruption_and_copy_isolation(tmp_path, mona_cli, mona_origin):
    first, second, third = (tmp_path / name for name in ("first", "second", "third"))
    body = b"independent data"
    pin = _new_remote(mona_cli, mona_origin, first, "a", body, path="first.bin")
    _ok(mona_cli, "--project", first, "sync", "--method", "copy")
    _new_remote(mona_cli, mona_origin, second, "b", body, path="second.bin")
    reused = _ok(mona_cli, "--project", second, "sync", "--method", "copy")
    assert reused["summary"]["received_bytes"] == 0
    assert mona_origin.body_calls == {"/a": 1}
    blob = mona_cli.cache.object_path(pin)
    (first / "first.bin").write_bytes(b"mutated workspace")
    assert (second / "second.bin").read_bytes() == blob.read_bytes() == body
    assert not (second / "second.bin").samefile(blob)
    blob.chmod(0o600)
    blob.write_bytes(b"X" * len(body))
    code, diagnosed = mona_cli("cache", "verify", f"{pin.sha256}:{pin.size}")
    assert code != 0 and "cache_corrupt" in _codes(diagnosed)
    assert (second / "second.bin").read_bytes() == body
    _new_remote(mona_cli, mona_origin, third, "c", body)
    repaired = _ok(mona_cli, "--project", third, "sync")
    assert repaired["summary"]["received_bytes"] == len(body)
    assert (third / "c").read_bytes() == blob.read_bytes() == body
    assert mona_origin.body_calls == {"/a": 1, "/c": 1}


def test_at15_at16_at19_exact_budget_read_only_pool_and_unknown_size(tmp_path, mona_cli, mona_origin):
    project = tmp_path / "study"
    project.mkdir()
    bodies = {key: key.encode() * size for key, size in zip("ABCDEFG", (100, 200, 300, 400, 500, 600, 500))}
    bodies["G"] = bodies["E"]
    snapshot = _fixed(project, mona_origin, bodies)
    (project / "A").write_bytes(bodies["A"])
    for key in ("B", "F"):
        _cache_seed(mona_cli.cache, bodies[key])
    pool = _pool(tmp_path / "read-only", bodies["C"])
    for path in sorted(pool.root.rglob("*"), reverse=True):
        if path.name != "pooled":
            path.chmod(0o555 if path.is_dir() else 0o444)
    pool.root.chmod(0o555)
    before = {path.relative_to(pool.root): path.read_bytes() for path in pool.root.rglob("*") if path.is_file()}
    mona_origin.payloads.update({"/D": bodies["D"], "/E": bodies["E"]})
    try:
        review = _ok(mona_cli, "--project", project, "plan", "--max-download-bytes", "900", pools=(pool,))
        totals = review["summary"]
        assert tuple(totals[key] for key in (
            "logical_inputs", "unique_contents", "total_logical_bytes", "total_unique_bytes",
            "new_download_contents", "new_download_bytes",
        )) == (7, 6, 2600, 2100, 2, 900)
        code, limited = mona_cli("--project", project, "sync", "--max-download-bytes", "899", pools=(pool,))
        assert code != 0 and "budget_exceeded" in _codes(limited)
        assert not mona_origin.body_calls
        acquired = _ok(
            mona_cli, "--project", project, "sync", "--max-download-bytes", "900", "--concurrency", "2",
            pools=(pool,),
        )
        assert acquired["summary"]["received_bytes"] == 900
        assert mona_origin.body_calls == {"/D": 1, "/E": 1}
        assert {key: (project / key).read_bytes() for key in bodies} == bodies
        assert read_snapshot(project / "inputs.mona.json") == snapshot
        assert {path.relative_to(pool.root): path.read_bytes() for path in pool.root.rglob("*") if path.is_file()} == before
    finally:
        pool.root.chmod(0o700)
        for path in pool.root.rglob("*"):
            if path.is_dir():
                path.chmod(0o700)

    unknown = tmp_path / "unknown"
    _new_remote(mona_cli, mona_origin, unknown, "unknown", b"?bytes")
    mona_origin.lengths_unknown.add("/unknown")
    code, rejected = mona_cli("--project", unknown, "sync", "--max-download-bytes", "500")
    assert code != 0 and "unknown_size" in _codes(rejected)
    assert mona_origin.body_calls == {"/D": 1, "/E": 1}
    assert not (unknown / "inputs.mona.json").exists()


def test_at17_at51_stale_approvals_deny_expansion_and_allow_verified_reuse(tmp_path, mona_cli, mona_origin):
    project = tmp_path / "study"
    project.mkdir()
    payloads = {"a": b"fixed A", "b": b"fixed B"}
    mona_origin.payloads.update({"/" + key: data for key, data in payloads.items()})
    _fixed(project, mona_origin, payloads)
    pin = _cache_seed(mona_cli.cache, payloads["a"])
    training = tmp_path / "analysis"
    second = tmp_path / "wrong-analysis"
    approval = _ok(
        mona_cli, "--project", project, "plan", "--target", training, "--request", "a",
        "--max-download-bytes", "0", "--approve",
    )["summary"]["approval_id"]

    for args in (("--target", second, "--request", "a"), ("--target", training, "--request", "b")):
        code, denied = mona_cli("--project", project, "sync", "--approval", approval, *args)
        assert code != 0 and "approval_mismatch" in _codes(denied)
    mona_cli.cache.object_path(pin).unlink()
    code, drifted = mona_cli("--project", project, "sync", "--approval", approval, "--target", training, "--request", "a")
    assert code != 0 and "budget_exceeded" in _codes(drifted)
    assert not mona_origin.body_calls
    assert not training.exists() and not second.exists()

    approved = _ok(
        mona_cli, "--project", project, "plan", "--target", training, "--request", "a",
        "--max-download-bytes", str(pin.size), "--approve",
    )["summary"]["approval_id"]
    _cache_seed(mona_cli.cache, payloads["a"])
    output = _ok(
        mona_cli, "--project", project, "sync", "--approval", approved, "--target", training, "--request", "a",
    )
    assert output["summary"]["received_bytes"] == 0
    assert (training / "a").read_bytes() == payloads["a"]
    assert not (training / "b").exists()
    assert not mona_origin.body_calls


def test_at18_at20_offline_restore_and_external_index_detects_mutation(tmp_path, mona_cli, mona_origin, monkeypatch):
    import socket

    project = tmp_path / "source"
    project.mkdir()
    body = b"external file"
    _fixed(project, mona_origin, {"reads": body})
    external = tmp_path / "external"
    external.mkdir()
    stored = external / "registered"
    stored.write_bytes(body)
    _ok(mona_cli, "register", "registered", "--root", external)
    destination = tmp_path / "destination"
    definition = project / "inputs.mona.json"

    def no_dns(*args, **kwargs):
        raise AssertionError("Offline mode attempted networking")

    with monkeypatch.context() as offline:
        offline.setattr(socket, "getaddrinfo", no_dns)
        offline.setattr(socket, "create_connection", no_dns)
        _ok(mona_cli, "plan", definition, "--target", destination, "--offline")
        _ok(mona_cli, "restore", definition, "--target", destination, "--offline")
        _ok(mona_cli, "verify", definition, "--target", destination, "--offline")
        stored.write_bytes(b"x" * len(body))
        missing = tmp_path / "missing"
        code, result = mona_cli("restore", definition, "--target", missing, "--offline")
        assert code != 0
        assert {"content_missing", "offline", "content_mismatch"} & _codes(result)
        assert not (missing / "reads").exists()
    assert (destination / "reads").read_bytes() == body
    assert not mona_origin.body_calls and not mona_origin.metadata_calls


def test_at23_failed_member_keeps_old_snapshot_and_resumes_verified_partial(tmp_path, mona_cli, mona_origin):
    project = tmp_path / "study"
    _new_remote(mona_cli, mona_origin, project, "baseline", b"baseline")
    _ok(mona_cli, "--project", project, "sync")
    fixed = (project / "inputs.mona.json").read_bytes()
    bodies = {"finished": b"done", "interrupted": b"x" * 1000}
    cut = 250
    for key, body in bodies.items():
        mona_origin.payloads["/" + key] = body
        _ok(mona_cli, "--project", project, "add", mona_origin.url + "/" + key,
            "--key", key, "--sha256", Content.from_bytes(body).sha256)
    mona_origin.interrupted["/interrupted"] = cut
    code, partial = mona_cli("--project", project, "sync", "--concurrency", "2")
    assert code != 0 and partial["status"] == "partial"
    assert "transfer_interrupted" in _codes(partial)
    assert (project / "inputs.mona.json").read_bytes() == fixed
    assert (project / "finished").read_bytes() == bodies["finished"]
    assert not (project / "interrupted").exists()
    pin = Content.from_bytes(bodies["interrupted"])
    assert not mona_cli.cache.object_path(pin).exists()
    assert (project / "mona.pending.json").is_file()

    result = _ok(mona_cli, "--project", project, "resume")
    assert result["summary"]["received_bytes"] == len(bodies["interrupted"]) - cut
    assert (project / "interrupted").read_bytes() == bodies["interrupted"]
    assert not (project / "mona.pending.json").exists()
    assert mona_origin.range_calls == [("/interrupted", f"bytes={cut}-")]
    assert mona_origin.body_calls == {"/baseline": 1, "/finished": 1, "/interrupted": 2}


@pytest.mark.parametrize("method", ("reflink", "symlink"))
def test_at21_requested_placement_strategy_and_isolated_bytes(tmp_path, mona_cli, mona_origin, monkeypatch, method):
    from os import O_CREAT, O_EXCL, O_WRONLY, dup, fdopen
    from os import open as open_at
    from shutil import copyfileobj

    # The fixture host can lack FICLONE or a read-only mount. Substitute the
    # filesystem primitive and exercise the real placement and verification path.
    def clone(source, directory, name, stage=None):
        with (
            fdopen(dup(source), "rb") as upstream,
            fdopen(open_at(name, O_CREAT | O_EXCL | O_WRONLY, 0o600, dir_fd=directory), "wb") as output,
        ):
            if stage is not None:
                import os

                from mona.core.state import FileIdentity

                stage.record_file(FileIdentity.from_stat(os.fstat(output.fileno())))
            copyfileobj(upstream, output)

    payload = b"independent placement strategy"
    original = tmp_path / "source"
    other = tmp_path / "second"
    for project in (original, other):
        project.mkdir()
        _fixed(project, mona_origin, {"data": payload})
    pools = ()
    if method == "reflink":
        monkeypatch.setattr("mona.storage.placement._clone", clone)
        pin = _cache_seed(mona_cli.cache, payload)
        backing = mona_cli.cache.object_path(pin)
    else:
        monkeypatch.setattr("mona.storage.placement._readonly", lambda _: True)
        pool = _pool(tmp_path / "shared", payload)
        pools = (replace(pool, trusted_readonly=True),)
        backing = pool.root / "pooled"

    for project in (original, other):
        completed = _ok(
            mona_cli, "--project", project, "sync", "--offline", "--method", method, "--details", pools=pools,
        )
        assert [row["method"] for row in completed["details"]["items"] if "method" in row] == [method]
        _ok(mona_cli, "--project", project, "verify", "--offline", pools=pools)
    changed = original / "data"
    if method == "symlink":
        assert changed.is_symlink()
        assert changed.readlink() == backing
        changed.unlink()
    else:
        assert not changed.samefile(backing)
    changed.write_bytes(b"workspace edit")
    assert (other / "data").read_bytes() == backing.read_bytes() == payload
    assert not mona_origin.body_calls


def test_healthy_local_input_has_no_missing_storage_diff(tmp_path, mona_cli):
    project = tmp_path / "study"
    _ok(mona_cli, "init", project)
    (project / "local").write_bytes(b"local original")
    _ok(mona_cli, "--project", project, "add", "local", "--key", "local", "--provider", "local")
    _ok(mona_cli, "--project", project, "sync", "--offline")
    for command in ("verify", "sync"):
        result = _ok(mona_cli, "--project", project, command, "--offline")
        assert not any(
            row["code"] == "local_content_required"
            for change in result["delta"]["changes"] for row in change["diagnostics"]
        )
