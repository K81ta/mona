from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

import pytest

from mona.contracts.diagnostics import ErrorCode, OperationError
from mona.contracts.storage import TransferBudget, TransferReservation
from mona.storage.budget import OperationBudget


def test_reservation_releases_unused_bytes_but_retains_failed_attempt_bytes():
    budget = OperationBudget(100)
    assert isinstance(budget, TransferBudget)
    with budget.reserve(100) as attempt:
        assert isinstance(attempt, TransferReservation)
        attempt.consume(30)
        assert attempt.remaining_bytes == 70
        assert budget.remaining_bytes == 0
    assert budget.remaining_bytes == 70
    with pytest.raises(OperationError) as exc, budget.reserve(100):
        pytest.fail("retry must fit the unused balance")
    assert exc.value.diagnostic.code is ErrorCode.BUDGET_EXCEEDED
    with budget.reserve(70) as attempt:
        attempt.consume(70)
    assert budget.consumed_bytes == 100


def test_reservations_are_atomic_for_parallel_downloads():
    budget = OperationBudget(100)
    start = Barrier(2)
    rejected = Event()

    def download():
        start.wait(timeout=3)
        try:
            with budget.reserve(70) as attempt:
                assert rejected.wait(timeout=3)
                attempt.consume(70)
                return True
        except OperationError as exc:
            assert exc.diagnostic.code is ErrorCode.BUDGET_EXCEEDED
            rejected.set()
            return False

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(lambda _: download(), range(2))) == [False, True]
    assert budget.consumed_bytes == 70


def test_unknown_budget_is_opt_in_and_overrun_byte_is_charged():
    with pytest.raises(OperationError) as exc, OperationBudget(100).reserve(None):
        pytest.fail("unknown body length must be explicitly allowed")
    assert exc.value.diagnostic.code is ErrorCode.UNKNOWN_SIZE
    budget = OperationBudget(100, allow_unknown_size=True)
    with budget.reserve(None) as unknown:
        assert unknown.remaining_bytes == 100
        with pytest.raises(OperationError) as exc:
            unknown.consume(101)
        assert exc.value.diagnostic.code is ErrorCode.BUDGET_EXCEEDED
    assert budget.consumed_bytes == 101
    assert budget.remaining_bytes == 0
