"""Regressions for operation-wide policy counters and foreign staged files."""

import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from io import BytesIO
from threading import Barrier, BrokenBarrierError

import pytest

from mona.contracts.common import ExecutionPolicy
from mona.contracts.diagnostics import ErrorCode
from mona.contracts.sources import TransportLocation
from mona.contracts.storage import TransferRequest, TransferStatus
from mona.core.models import Content, Source
from mona.storage.budget import OperationBudget
from mona.storage.transfer import TransferEngine
from mona.storage.transport import Body, Representation

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX descriptor-relative transfer staging")
_PAYLOAD = b"abc"


def _request(path):
    url = "https://origin.example/data"
    return TransferRequest(
        path.name, Source("url", url=url), (TransportLocation(url),), path,
        expected=Content.from_bytes(_PAYLOAD),
    )


def test_policy_limit_applies_across_concurrent_batches_sharing_one_budget(tmp_path, monkeypatch):
    barrier = Barrier(2)

    @contextmanager
    def fake_open_body(*args, **kwargs):
        try:
            barrier.wait(timeout=0.5)
        except BrokenBarrierError:
            # One batch may be rejected before a body reader is opened.
            pass
        yield Body(BytesIO(_PAYLOAD).read, 0, len(_PAYLOAD), None)

    monkeypatch.setattr("mona.storage.transfer.open_body", fake_open_body)
    policy = ExecutionPolicy(max_download_bytes=len(_PAYLOAD))
    budget = OperationBudget()
    engine = TransferEngine(retries=0)

    def acquire(request):
        result, = engine.acquire((request,), policy=policy, budget=budget)
        return result

    paths = (tmp_path / "one", tmp_path / "two")
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = tuple(workers.map(acquire, map(_request, paths)))

    assert sum(result.received_bytes for result in results) == budget.consumed_bytes == len(_PAYLOAD)
    assert sum(result.status is TransferStatus.COMPLETE for result in results) == 1
    assert sum(path.exists() for path in paths) == 1
    assert any(result.diagnostics[0].code is ErrorCode.BUDGET_EXCEEDED for result in results if result.diagnostics)


def test_transfer_preserves_a_foreign_link_at_the_resume_record_name(tmp_path, monkeypatch):
    representation = Representation(Content.from_bytes(b"https://origin.example/data").sha256, '"v1"', len(_PAYLOAD))
    responses = iter((_PAYLOAD[:1], _PAYLOAD))

    @contextmanager
    def fake_open_body(*args, **kwargs):
        yield Body(BytesIO(next(responses)).read, 0, len(_PAYLOAD), representation)

    monkeypatch.setattr("mona.storage.transfer.open_body", fake_open_body)
    staging = tmp_path / "proposed"
    request = _request(staging)
    engine = TransferEngine(retries=0)
    interrupted, = engine.acquire((request,), policy=ExecutionPolicy(), budget=OperationBudget())
    assert interrupted.status is TransferStatus.INTERRUPTED
    assert not staging.exists()

    record, = tmp_path.glob("*.json")
    partial, = tmp_path.glob("*.part")
    original = tmp_path / "researcher-file"
    expected_record = record.read_bytes()
    record.rename(original)
    os.link(original, record)

    result, = engine.acquire((request,), policy=ExecutionPolicy(), budget=OperationBudget())

    assert result.status is TransferStatus.FAILED
    assert result.diagnostics[0].code is ErrorCode.PATH_CONFLICT
    assert result.received_bytes == 0
    assert not staging.exists()
    assert partial.read_bytes() == _PAYLOAD[:1]
    assert record.read_bytes() == original.read_bytes() == expected_record
    assert os.path.samefile(record, original)
