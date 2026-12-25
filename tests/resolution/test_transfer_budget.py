from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from mona.contracts.diagnostics import ErrorCode, OperationError
from mona.contracts.storage import TransferBudget, TransferReservation
from mona.resolution.transfer_budget import TransferByteBudget


def test_every_attempt_charges_body_bytes_and_releases_unused_reservation():
    budget = TransferByteBudget(7)
    assert isinstance(budget, TransferBudget)
    with budget.reserve(5) as first:
        assert isinstance(first, TransferReservation)
        first.consume(2)
        assert first.remaining_bytes == 3
        with pytest.raises(OperationError) as rejected, budget.reserve(3):
            pass
        assert rejected.value.diagnostic.code is ErrorCode.BUDGET_EXCEEDED
    assert first.remaining_bytes == 0
    with budget.reserve(5) as second:
        second.consume(5)
    assert budget.consumed_bytes == 7
    with budget.reserve(0) as empty:
        empty.consume(0)


def test_unknown_size_requires_permission_under_a_limit():
    with pytest.raises(OperationError) as rejected, TransferByteBudget(7).reserve(None):
        pass
    assert rejected.value.diagnostic.code is ErrorCode.UNKNOWN_SIZE
    budget = TransferByteBudget(7, allow_unknown_size=True)
    with budget.reserve(None) as reservation:
        assert reservation.remaining_bytes == 7
        reservation.consume(6)
        assert reservation.remaining_bytes == 1
    with budget.reserve(1) as last:
        last.consume(1)
    assert budget.consumed_bytes == 7
    unlimited = TransferByteBudget(None)
    with unlimited.reserve(None) as unbounded:
        assert unbounded.remaining_bytes is None
        unbounded.consume(100)
    assert unlimited.consumed_bytes == 100


def test_unexpected_bytes_are_counted_even_when_the_attempt_fails():
    budget = TransferByteBudget(10)
    with budget.reserve(3) as malformed:
        with pytest.raises(OperationError) as rejected:
            malformed.consume(4)
        assert rejected.value.diagnostic.code is ErrorCode.CONTENT_MISMATCH
    assert budget.consumed_bytes == 4
    with budget.reserve(6) as over_budget:
        with pytest.raises(OperationError) as stopped:
            over_budget.consume(7)
        assert stopped.value.diagnostic.code is ErrorCode.BUDGET_EXCEEDED
    assert budget.consumed_bytes == 11
    with pytest.raises(OperationError) as exhausted, budget.reserve(0):
        pass
    assert exhausted.value.diagnostic.code is ErrorCode.BUDGET_EXCEEDED


def test_parallel_attempts_cannot_reserve_the_same_body_capacity():
    budget = TransferByteBudget(10)
    ready = Event()
    release = Event()

    def first():
        with budget.reserve(7) as held:
            ready.set()
            assert release.wait(5)
            held.consume(7)

    with ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(first)
        assert ready.wait(5)
        try:
            with pytest.raises(OperationError) as rejected, budget.reserve(4):
                pass
            assert rejected.value.diagnostic.code is ErrorCode.BUDGET_EXCEEDED
            with budget.reserve(3) as concurrent:
                concurrent.consume(3)
        finally:
            release.set()
        worker.result(5)
    assert budget.consumed_bytes == 10
