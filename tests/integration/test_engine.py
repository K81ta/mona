"""Exercise real placement, durable checkpoints, and body transfer through the application engine."""

from collections import Counter
from contextlib import contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import urlsplit

import httpx
import pytest

from mona.application.engine import ExecutionEngine
from mona.contracts.common import (
    CompletenessStatus,
    ExecutionPolicy,
    InputScope,
    Selector,
    SelectorKind,
)
from mona.contracts.diagnostics import ErrorCode, OperationError, Severity
from mona.contracts.resolution import ApprovalLimits, PlanOperation
from mona.contracts.storage import PlacementMode
from mona.core.intent import Intent, Request, write_intent
from mona.core.models import Content
from mona.core.snapshot import read_snapshot, write_snapshot
from mona.core.state import PlacementMethod
from mona.sources.registry import default_registry
from mona.storage.cache import PrivateCache
from mona.storage.service import StorageService
from mona.storage.transfer import TransferEngine
from mona.storage.transport import open_body

_OFFLINE = ExecutionPolicy(offline=True)
_HOST = "https://archive.example.org"


@pytest.fixture
def origin():
    payloads = {}
    metadata_calls = Counter()
    body_calls = Counter()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body_calls[self.path] += 1
            if self.path not in payloads:
                self.send_error(404)
                return
            payload = payloads[self.path]
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    def metadata(request):
        path = request.url.path
        metadata_calls[path] += 1
        if request.method != "HEAD" or path not in payloads:
            return httpx.Response(404)
        payload = payloads[path]
        return httpx.Response(200, headers={"Content-Length": str(len(payload))})

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()

        @contextmanager
        def open_fixture_body(location, **options):
            assert urlsplit(location.url).netloc == urlsplit(_HOST).netloc
            path = urlsplit(location.url).path
            mapped = replace(location, url=f"http://127.0.0.1:{server.server_port}{path}")
            with open_body(mapped, **options) as body:
                yield body

        try:
            yield payloads, metadata_calls, body_calls, httpx.MockTransport(metadata), open_fixture_body
        finally:
            server.shutdown()
            thread.join()


@contextmanager
def _engine(tmp_path, project, *, origin=None, enable_cache=True):
    transport = origin[3] if origin is not None else None
    opener = origin[4] if origin is not None else None
    cache = PrivateCache(tmp_path / "cache", enabled=enable_cache)
    storage = StorageService(cache=cache, transfer=TransferEngine(retries=0, body_opener=opener))
    with default_registry(transport=transport) as providers:
        yield ExecutionEngine(
            project, providers=providers, storage=storage, public_providers=providers, staging_root=tmp_path,
            approval_root=tmp_path / "approvals",
        )


def _write_intent(project, *requests):
    write_intent(project / "mona.toml", Intent(requests), overwrite=True)


def _url(key, *, output=None, checksum=None):
    return Request(key, "url", url=f"{_HOST}/{key}.bin", output=output,
                   expected_checksums={"sha256": checksum} if checksum else {})


def _assert_complete(result):
    assert tuple(row for row in result.diagnostics if row.severity is Severity.ERROR) == ()
    assert result.completeness.snapshot is CompletenessStatus.COMPLETE
    assert result.completeness.workspace is CompletenessStatus.COMPLETE


def test_local_offline_sync_status_verify_release_and_exact_restore(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "original.bin").write_bytes(b"local bytes")
    _write_intent(project, Request("local", "local", path="original.bin", output="data/local.bin"))

    with _engine(tmp_path, project) as engine:
        assert engine.status().completeness.snapshot is CompletenessStatus.INCOMPLETE
        preview = engine.plan(policy=_OFFLINE)
        assert preview.totals.blockers == 0
        assert not (project / ".mona").exists()
        result = engine.execute(policy=_OFFLINE)
        _assert_complete(result)
        snapshot = read_snapshot(project / "inputs.mona.json")
        assert (project / "data/local.bin").read_bytes() == b"local bytes"
        assert engine.verify(policy=_OFFLINE).completeness.integrity is CompletenessStatus.COMPLETE

        planned = engine.release(dry_run=True)
        assert planned.releasable == (snapshot.inputs[0].id,)
        state = engine.release()
        assert state.entries[0].released
        assert not (project / "data/local.bin").exists()
        assert (project / "original.bin").read_bytes() == b"local bytes"
        again = engine.execute(policy=_OFFLINE)
        assert not (project / "data/local.bin").exists(), again.diagnostics
        _assert_complete(engine.execute(PlanOperation.RESTORE, policy=_OFFLINE))

        # An explicit old Snapshot consults no edited project metadata.
        _write_intent(project, Request("local", "local", path="unavailable.bin"))
        target = tmp_path / "analysis"
        target.mkdir()
        isolated = StorageService(cache=engine.storage.cache, workspace_sources=((engine.files, snapshot),))
        with ExecutionEngine(
            project, storage=isolated, providers=engine.providers, staging_root=tmp_path,
            public_providers=engine.providers,
        ) as historical:
            restored = historical.execute(
                PlanOperation.MATERIALIZE, snapshot=snapshot, target=target,
                mode=PlacementMode.STRICT, policy=_OFFLINE,
            )
            _assert_complete(restored)
            assert sorted(path.relative_to(target).as_posix() for path in target.rglob("*")) == [
                "data", "data/local.bin",
            ]


def test_project_cache_reuse_and_approval_are_durable(tmp_path, origin):
    payloads, _, bodies, *_ = origin
    payloads["/a.bin"] = b"shared bytes"
    checksum = Content.from_bytes(payloads["/a.bin"]).sha256
    first, second = (tmp_path / name for name in ("first", "second"))
    for project in (first, second):
        project.mkdir()
        _write_intent(project, _url("a", checksum=checksum))
    policy = ExecutionPolicy(max_download_bytes=len(payloads["/a.bin"]))
    with _engine(tmp_path, first, origin=origin) as engine:
        plan = engine.plan(policy=policy, method=PlacementMethod.COPY)
        assert plan.totals.new_download_bytes == len(payloads["/a.bin"])
        assert list(first.iterdir()) == [first / "mona.toml"]
        approval = engine.approve(plan, limits=ApprovalLimits(len(payloads["/a.bin"])))
        assert engine.storage.cache.usage().entries == 0

    with _engine(tmp_path, second, origin=origin) as other:
        _assert_complete(other.execute(policy=policy))
        assert other.storage.cache.usage().entries == 1
    with _engine(tmp_path, first, origin=origin) as engine:
        denied = engine.execute(policy=policy, approval_id=approval.id)
        assert any(row.code is ErrorCode.APPROVAL_MISMATCH for row in denied.diagnostics)
        outcome = engine.execute(policy=policy, method=PlacementMethod.COPY, approval_id=approval.id)
        assert outcome.received_bytes == 0
        _assert_complete(outcome)
        assert bodies == {"/a.bin": 1}
        assert (first / "a.bin").read_bytes() == payloads["/a.bin"]


def test_transfer_without_cache_and_environment_independent_pending_resume(tmp_path, origin):
    payloads, metadata, bodies, *_ = origin
    payloads.update({"/a.bin": b"first", "/b.bin": b"second"})
    first, second = (tmp_path / name for name in ("first", "second"))
    for project in (first, second):
        project.mkdir()
    _write_intent(first, _url("a"), _url("b"))
    with _engine(tmp_path, first, origin=origin, enable_cache=False) as engine:
        adopted = engine.resolve()
        assert adopted.project.pending is not None
        assert len(adopted.project.pending.unpinned) == 2
        assert not bodies
        a = next(item.id for item in adopted.project.pending.inputs if item.path == "a.bin")
        scope = InputScope(False, (Selector(SelectorKind.LOGICAL_INPUT, a),))
        trial = engine.execute(scope=scope)
        assert trial.completeness.snapshot is CompletenessStatus.INCOMPLETE
        assert trial.completeness.workspace is CompletenessStatus.COMPLETE
        assert (first / "a.bin").read_bytes() == payloads["/a.bin"]
        assert engine.storage.cache.usage().entries == 0
        partial = engine.pending.partial_snapshot(trial.project, scope)
        write_snapshot(first / "trial.mona.json", partial)
        assert read_snapshot(first / "trial.mona.json") == partial
        for name in ("mona.toml", "mona.pending.json"):
            (second / name).write_bytes((first / name).read_bytes())
        (second / "a.bin").write_bytes((first / "a.bin").read_bytes())

    with _engine(tmp_path, second, origin=origin, enable_cache=False) as engine:
        before = metadata.copy()
        state = engine.status()
        assert state.completeness.snapshot is CompletenessStatus.INCOMPLETE
        assert metadata == before
        final = engine.resume()
        _assert_complete(final)
        assert final.project.pending is None
        assert not (second / "mona.pending.json").exists()
        assert bodies == {"/a.bin": 1, "/b.bin": 1}
        with pytest.raises(OperationError) as exc:
            engine.resume()
        assert exc.value.diagnostic.code is ErrorCode.PENDING_MISSING


def test_explicit_revision_keeps_old_snapshot_usable_at_separate_targets(tmp_path, origin):
    payloads, _, bodies, *_ = origin
    payloads["/a.bin"] = b"v1 fixture"
    project = tmp_path / "project"
    project.mkdir()
    _write_intent(project, _url("a", checksum=Content.from_bytes(payloads["/a.bin"]).sha256))

    with _engine(tmp_path, project, origin=origin) as engine:
        initial = engine.execute()
        _assert_complete(initial)
        old = initial.project.snapshot
        payloads["/a.bin"] = b"v2 updated fixture bytes"
        _write_intent(project, _url("a", checksum=Content.from_bytes(payloads["/a.bin"]).sha256))

        ordinary = engine.execute()
        assert any(note.code is ErrorCode.CONTENT_CHANGE_REQUIRES_APPROVAL for note in ordinary.diagnostics)
        assert read_snapshot(project / "inputs.mona.json") == old
        assert bodies == {"/a.bin": 1}

        revised_target = tmp_path / "revised"
        update = engine.execute(
            PlanOperation.UPDATE, target=revised_target, policy=ExecutionPolicy(allow_content_change=True),
        )
        _assert_complete(update)
        revised = update.project.snapshot
        assert revised.inputs[0].id == old.inputs[0].id
        assert revised.dataset_id != old.dataset_id
        assert (project / "a.bin").read_bytes() == b"v1 fixture"
        assert (revised_target / "a.bin").read_bytes() == b"v2 updated fixture bytes"

        historical = tmp_path / "historical"
        _assert_complete(engine.execute(
            PlanOperation.RESTORE, snapshot=old, target=historical, policy=_OFFLINE,
        ))
        assert (historical / "a.bin").read_bytes() == b"v1 fixture"
        assert read_snapshot(project / "inputs.mona.json") == revised
        assert bodies == {"/a.bin": 2}
