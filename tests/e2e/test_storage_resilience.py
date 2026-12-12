"""CLI tests for concurrent execution, staged transfer accounting and fault recovery."""

from contextlib import contextmanager
from json import loads
from os import environ
from pathlib import Path
from subprocess import PIPE, Popen
from sys import executable
from threading import Event

import pytest
from test_storage import _cache_seed, _codes, _fixed, _new_remote, _ok

import mona
from mona.contracts.storage import SharedPoolSpec
from mona.core.intent import read_intent
from mona.core.models import Content
from mona.core.snapshot import read_snapshot
from mona.storage import journal, placement
from mona.storage.cache import PrivateCache
from mona.storage.transfer import TransferEngine


def test_at16_retry_consumes_earlier_body_bytes_without_publishing_partial(tmp_path, mona_cli, mona_origin):
    body = b"a" * 1000
    cut = 250
    mona_origin.interrupted["/tight"] = cut
    mona_origin.ignore_range.add("/tight")
    tight = tmp_path / "tight"
    _new_remote(mona_cli, mona_origin, tight, "tight", body)
    code, result = mona_cli("--project", tight, "sync", "--max-download-bytes", str(len(body) + cut - 1), retries=1)
    assert code != 0 and "budget_exceeded" in _codes(result)
    assert result["summary"]["received_bytes"] == cut
    assert not (tight / "inputs.mona.json").exists()
    assert not mona_cli.cache.object_path(Content.from_bytes(body)).exists()

    exact = tmp_path / "exact"
    new_body = body.replace(b"a", b"b")
    mona_origin.interrupted["/exact"] = cut
    mona_origin.ignore_range.add("/exact")
    _new_remote(mona_cli, mona_origin, exact, "exact", new_body)
    completed = _ok(
        mona_cli, "--project", exact, "sync", "--max-download-bytes", str(len(new_body) + cut), retries=1,
    )
    assert completed["summary"]["received_bytes"] == len(new_body) + cut
    assert (exact / "exact").read_bytes() == new_body
    assert mona_origin.body_calls == {"/tight": 2, "/exact": 2}


_CHILD = '''
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from sys import argv
from urllib.parse import urlsplit

from mona.application.context import Context
from mona.cli import main
from mona.sources.registry import default_registry
from mona.storage.cache import PrivateCache
from mona.storage.service import StorageService
from mona.storage.transfer import TransferEngine
from mona.storage.transport import open_body

project, shared, marker, staging = map(Path, argv[1:5])
port = int(argv[5])

@contextmanager
def body(location, **options):
    locator = urlsplit(location.url)
    assert locator.hostname == "archive.example.org"
    with open_body(replace(location, url=f"http://127.0.0.1:{port}{locator.path}"), **options) as opened:
        yield opened

class ObservedCache(PrivateCache):
    @contextmanager
    def writer(self, query):
        marker.touch()
        with super().writer(query) as writer:
            yield writer

with default_registry() as registry:
    storage = StorageService(cache=ObservedCache(shared), transfer=TransferEngine(retries=0, body_opener=body))
    def factory(root):
        return Context(root, registry=registry, storage=storage, staging_root=staging)

    raise SystemExit(main(["--json", "--project", str(project), "sync"], context_factory=factory))
'''


@contextmanager
def _process(args):
    package_root = Path(mona.__file__).resolve().parents[1]
    with Popen(
        [executable, "-c", _CHILD, *map(str, args)], stdout=PIPE, stderr=PIPE, text=True,
        cwd=args[0],
        env={**environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": str(package_root)},
    ) as process:
        try:
            yield process
        finally:
            if process.poll() is None:
                process.kill()


def test_at22_two_cli_processes_publish_one_content_object(tmp_path, mona_cli, mona_origin):
    body = b"remote bytes complete only"
    mona_origin.payloads["/reads"] = body
    pin = Content.from_bytes(body)
    first, second = (tmp_path / name for name in ("first", "second"))
    for project in (first, second):
        project.mkdir()
        _fixed(project, mona_origin, {"reads": body})
    cache = mona_cli.cache
    entered = Event()
    release_body = Event()
    mona_origin.body_barriers["/reads"] = (entered, release_body)
    markers = (tmp_path / "first-started", tmp_path / "second-started")
    args = [(project, cache.root, marker, tmp_path, mona_origin.server_port)
            for project, marker in zip((first, second), markers)]
    with _process(args[0]) as leader:
        if not entered.wait(10):
            pytest.fail(f"Host body was not opened (child status {leader.poll()}).")
        with _process(args[1]) as follower:
            for _ in range(1000):
                if markers[1].exists():
                    break
                assert follower.poll() is None
                Event().wait(0.01)
            assert markers[1].is_file()
            assert not cache.object_path(pin).exists()
            assert not (first / "reads").exists() and not (second / "reads").exists()
            release_body.set()
            stdout1, stderr1 = leader.communicate(timeout=10)
            stdout2, stderr2 = follower.communicate(timeout=10)
        assert (leader.returncode, follower.returncode) == (0, 0), (stdout1, stderr1, stdout2, stderr2)
    assert stderr1 == stderr2 == ""
    assert sorted(loads(out)["summary"]["received_bytes"] for out in (stdout1, stdout2)) == [0, len(body)]
    assert mona_origin.body_calls == {"/reads": 1}
    assert cache.usage().entries == 1
    assert cache.object_path(pin).read_bytes() == (first / "reads").read_bytes() == (second / "reads").read_bytes() == body
    assert read_snapshot(first / "inputs.mona.json") == read_snapshot(second / "inputs.mona.json")


def test_at36_planning_only_queries_index_and_memoizes_metadata(tmp_path, mona_cli, mona_origin, monkeypatch):
    project = tmp_path / "study"
    _ok(mona_cli, "init", project)
    body = b"same public bytes"
    mona_origin.payloads["/public"] = body
    checksum = Content.from_bytes(body).sha256
    for key in ("one", "two"):
        _ok(mona_cli, "--project", project, "add", mona_origin.url + "/public",
            "--key", key, "--placement", key, "--sha256", checksum)
    _cache_seed(mona_cli.cache, body)
    registered = tmp_path / "registered"
    registered.mkdir()
    paths = [f"entry-{index:04}.bin" for index in range(800)]
    for path in paths:
        (registered / path).write_bytes(path.encode())
    large = registered / "large.bin"
    with large.open("wb") as handle:
        handle.truncate(32 * 1024 * 1024)
    registered_listing = tmp_path / "registered.txt"
    registered_listing.write_text("\n".join((*paths, large.name)) + "\n")
    _ok(mona_cli, "register", "--root", registered, "--list", registered_listing)
    pool_root = tmp_path / "pool"
    pool_root.mkdir()
    pool = SharedPoolSpec("unindexed", pool_root, pool_root / "index.json")
    (pool_root / "not-in-index").write_bytes(body)

    def no_scan(*args, **kwargs):
        raise AssertionError("Planning ran a store scan or read file bodies")

    with monkeypatch.context() as planning:
        planning.setattr(Path, "rglob", no_scan)
        planning.setattr(PrivateCache, "_object_digests", no_scan)
        planning.setattr("mona.storage.inventory._measure", no_scan)
        planning.setattr("mona.storage.cache._measure_at", no_scan)
        result = _ok(mona_cli, "--project", project, "plan", "--details", pools=(pool,))
    assert result["summary"]["logical_inputs"] == 2
    assert result["summary"]["new_download_bytes"] == 0
    assert {item["path"] for item in result["details"]["items"]} == {"one/public", "two/public"}
    assert mona_origin.metadata_calls == {("HEAD", mona_origin.url + "/public"): 1}
    assert not mona_origin.body_calls


@pytest.mark.parametrize(
    "phase",
    ("intent", "adopt", "pin", "transfer", "cache", "write_snapshot", "switch_snapshot", "clear_pending", "placement"),
)
def test_at54_cli_reloads_interrupted_operations_without_adopting_new_membership(
    phase, tmp_path, mona_cli, mona_origin, monkeypatch,
):
    project = tmp_path / "study"
    baseline = _new_remote(mona_cli, mona_origin, project, "baseline", b"prior revision")
    _ok(mona_cli, "--project", project, "sync")
    old_snapshot = (project / "inputs.mona.json").read_bytes()
    current = {"first": b"new first", "second": b"new second"}
    for key, payload in current.items():
        mona_origin.payloads["/" + key] = payload

    def add(key):
        return mona_cli(
            "--project", project, "add", mona_origin.url + "/" + key,
            "--key", key, "--sha256", Content.from_bytes(current[key]).sha256,
        )

    if phase != "intent":
        assert add("first")[0] == 0 and add("second")[0] == 0
    if phase in {"pin", "write_snapshot", "switch_snapshot", "clear_pending"}:
        code, adopted = mona_cli("--project", project, "resolve")
        assert adopted["status"] == "partial", (code, adopted)
        assert adopted["summary"]["unpinned_inputs"] == 2
        assert adopted["summary"]["pinned_inputs"] == 1
        if phase != "pin":
            code, first = mona_cli("--project", project, "sync", "--request", "first")
            assert first["status"] == "partial", (code, first)

    write = journal._atomic_write_at
    unlink = journal.os.unlink
    replace_file = journal.os.replace
    download = TransferEngine._download
    publish = placement._publish_file

    def interrupted_write(directory, name, payload, **kwargs):
        write(directory, name, payload, **kwargs)
        if name == {
            "intent": "mona.toml", "adopt": "mona.pending.json", "pin": "mona.pending.json",
            "switch_snapshot": "inputs.mona.json",
        }.get(phase):
            raise KeyboardInterrupt

    def before_snapshot_switch(source, destination, *args, **kwargs):
        if destination == "inputs.mona.json" and kwargs.get("dst_dir_fd") is not None:
            raise KeyboardInterrupt
        replace_file(source, destination, *args, **kwargs)

    def interrupted_clear(name, *args, **kwargs):
        unlink(name, *args, **kwargs)
        if name == "mona.pending.json" and kwargs.get("dir_fd") is not None:
            raise KeyboardInterrupt

    def interrupted_download(self, *args, **kwargs):
        download(self, *args, **kwargs)
        raise KeyboardInterrupt

    def interrupted_cache(self, content, info):
        assert self.object_path(content).is_file()
        raise KeyboardInterrupt

    def interrupted_placement(*args, **kwargs):
        publish(*args, **kwargs)
        raise KeyboardInterrupt

    interruption = {
        "intent": (journal, "_atomic_write_at", interrupted_write),
        "adopt": (journal, "_atomic_write_at", interrupted_write),
        "pin": (journal, "_atomic_write_at", interrupted_write),
        "transfer": (TransferEngine, "_download", interrupted_download),
        "cache": (PrivateCache, "_record_object", interrupted_cache),
        "write_snapshot": (journal.os, "replace", before_snapshot_switch),
        "switch_snapshot": (journal, "_atomic_write_at", interrupted_write),
        "clear_pending": (journal.os, "unlink", interrupted_clear),
        "placement": (placement, "_publish_file", interrupted_placement),
    }[phase]
    with monkeypatch.context() as fault:
        fault.setattr(*interruption)
        if phase == "intent":
            code, interrupted = add("first")
        elif phase == "adopt":
            code, interrupted = mona_cli("--project", project, "resolve")
        elif phase == "pin":
            code, interrupted = mona_cli("--project", project, "sync", "--request", "first")
        else:
            code, interrupted = mona_cli("--project", project, "sync", "--concurrency", "1")
    assert (code, interrupted["status"]) == (130, "failed")
    assert [row["code"] for row in interrupted["diagnostics"]] == ["interrupted"]
    if phase not in {"placement", "switch_snapshot", "clear_pending"}:
        assert (project / "inputs.mona.json").read_bytes() == old_snapshot

    finalized = _ok(mona_cli, "--project", project, "sync")
    assert finalized["summary"]["pending_id"] is None
    assert not (project / ".mona" / "pending-transition.json").exists()
    assert not (project / ".mona" / "placement-transition.json").exists()
    assert not (project / "mona.pending.json").exists()
    expected = {"baseline": baseline, "first": Content.from_bytes(current["first"])}
    if phase != "intent":
        expected["second"] = Content.from_bytes(current["second"])
    assert {request.key for request in read_intent(project / "mona.toml").requests} == set(expected)
    assert {item.path: item.content for item in read_snapshot(project / "inputs.mona.json").inputs} == expected
    assert all(Content.from_bytes((project / path).read_bytes()) == content for path, content in expected.items())
