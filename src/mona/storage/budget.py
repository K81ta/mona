"""Operation-wide accounting of body bytes delivered to the transfer reader."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from threading import Lock

from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError
from mona.core.canonical import integer


def _exceeded() -> OperationError:
    return OperationError(Diagnostic(ErrorCode.BUDGET_EXCEEDED, "Download byte budget exceeded"))


class _Reservation:
    def __init__(self, budget: OperationBudget, remaining: int | None) -> None:
        self._budget = budget
        self._remaining = remaining
        self._closed = False

    @property
    def remaining_bytes(self) -> int | None:
        with self._budget._lock:
            if self._budget.max_bytes is not None and self._budget._consumed > self._budget.max_bytes:
                raise _exceeded()
            if self._remaining is None and self._budget.max_bytes is not None:
                return max(0, self._budget.max_bytes - self._budget._consumed - self._budget._reserved)
            return self._remaining

    def consume(self, received: int) -> None:
        integer(received)
        budget = self._budget
        with budget._lock:
            if self._closed:
                raise RuntimeError("Download reservation is closed")
            budget._consumed += received
            if self._remaining is not None:
                debit = min(received, self._remaining)
                self._remaining -= debit
                budget._reserved -= debit
            if budget.max_bytes is not None and budget._consumed + budget._reserved > budget.max_bytes:
                raise _exceeded()


class OperationBudget:
    """Share one instance across all body attempts in an operation.

    A known attempt reserves its predicted body length. An explicitly allowed
    unknown attempt reserves the available balance. Close releases unused bytes.
    A framing overrun can deliver one diagnostic byte beyond the reservation;
    that byte is charged before the reader stops. Socket and protocol buffers
    and HTTP/FTP framing do not count as application body bytes.
    """

    def __init__(self, max_bytes: int | None = None, *, allow_unknown_size: bool = False) -> None:
        if max_bytes is not None:
            integer(max_bytes)
        self._max_bytes = max_bytes
        self._allow_unknown_size = allow_unknown_size
        self._lock = Lock()
        self._consumed = 0
        self._reserved = 0

    def apply_limit(self, max_bytes: int, *, allow_unknown_size: bool) -> None:
        """Bind or tighten the policy ceiling for every user of this operation."""
        integer(max_bytes)
        with self._lock:
            if self._max_bytes is None:
                self._max_bytes = max_bytes
                self._allow_unknown_size = allow_unknown_size
            else:
                self._max_bytes = min(self._max_bytes, max_bytes)
                self._allow_unknown_size = self._allow_unknown_size and allow_unknown_size

    @property
    def max_bytes(self) -> int | None:
        return self._max_bytes

    @property
    def allow_unknown_size(self) -> bool:
        return self._allow_unknown_size

    @property
    def consumed_bytes(self) -> int:
        with self._lock:
            return self._consumed

    @property
    def remaining_bytes(self) -> int | None:
        with self._lock:
            if self.max_bytes is None:
                return None
            return max(0, self.max_bytes - self._reserved - self._consumed)

    @contextmanager
    def reserve(self, size: int | None) -> Iterator[_Reservation]:
        if size is not None:
            integer(size)
        with self._lock:
            remaining = None
            if self.max_bytes is not None:
                available = self.max_bytes - self._reserved - self._consumed
                if size is None and not self.allow_unknown_size:
                    raise OperationError(Diagnostic(ErrorCode.UNKNOWN_SIZE, "Download size is unknown"))
                remaining = available if size is None else size
                if available < remaining or available < 0:
                    raise _exceeded()
                self._reserved += remaining
            reservation = _Reservation(self, remaining)
        try:
            yield reservation
        finally:
            with self._lock:
                if reservation._remaining is not None:
                    self._reserved -= reservation._remaining
                    reservation._remaining = 0
                reservation._closed = True
