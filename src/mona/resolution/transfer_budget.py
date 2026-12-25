"""Operation-wide body-byte accounting for normal and independent transfers."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from threading import Lock

from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError
from mona.contracts.storage import TransferReservation
from mona.core.canonical import integer


def _error(code: ErrorCode, message: str) -> OperationError:
    return OperationError(Diagnostic(code, message))


class TransferByteBudget:
    """Reserve body-byte capacity and account for actual bytes across attempts.

    A transfer must bound its reads by the reservation capacity. Bytes already
    received are recorded if a transfer reports a larger chunk than authorized,
    and the attempt fails. Network framing and buffered bytes are outside the
    body bytes reported through consume.
    """

    def __init__(self, limit: int | None, *, allow_unknown_size: bool = False) -> None:
        self._limit = integer(limit) if limit is not None else None
        self._allow_unknown_size = allow_unknown_size
        self._lock = Lock()
        self._consumed = 0
        self._reserved = 0

    @property
    def limit(self) -> int | None:
        return self._limit

    @property
    def consumed_bytes(self) -> int:
        with self._lock:
            return self._consumed

    @contextmanager
    def reserve(self, size: int | None) -> Iterator[TransferReservation]:
        if size is not None:
            integer(size)
        with self._lock:
            available = None if self._limit is None else self._limit - self._consumed - self._reserved
            if size is None and available is not None and not self._allow_unknown_size:
                raise _error(ErrorCode.UNKNOWN_SIZE, "A transfer with unknown size cannot reserve limited capacity.")
            reserved = size if size is not None else available
            if available is not None and (available < 0 or (reserved is not None and reserved > available)):
                raise _error(ErrorCode.BUDGET_EXCEEDED, "The transfer exceeds the remaining operation byte budget.")
            if reserved is not None:
                self._reserved += reserved
            reservation = _ByteReservation(self, reserved, known_size=size is not None)
        try:
            yield reservation
        finally:
            reservation._close()


class _ByteReservation:
    def __init__(self, budget: TransferByteBudget, remaining: int | None, *, known_size: bool) -> None:
        self._budget = budget
        self._remaining = remaining
        self._known_size = known_size
        self._closed = False

    @property
    def remaining_bytes(self) -> int | None:
        budget = self._budget
        with budget._lock:
            if self._closed:
                return 0
            if budget._limit is None:
                return self._remaining
            available = max(0, budget._limit - budget._consumed)
            return available if self._remaining is None else min(available, self._remaining)

    def consume(self, received: int) -> None:
        integer(received)
        budget = self._budget
        with budget._lock:
            if self._closed:
                raise _error(ErrorCode.INTERNAL_ERROR, "A completed transfer reservation cannot receive more bytes.")
            budget._consumed += received
            excess = False
            if self._remaining is not None:
                charged = min(received, self._remaining)
                self._remaining -= charged
                budget._reserved -= charged
                excess = received > charged
            if budget._limit is not None and budget._consumed > budget._limit:
                raise _error(ErrorCode.BUDGET_EXCEEDED, "Received body bytes exceeded the operation byte budget.")
            if excess:
                if self._known_size:
                    raise _error(ErrorCode.CONTENT_MISMATCH, "The transfer exceeded its expected body size.")
                raise _error(ErrorCode.BUDGET_EXCEEDED, "The transfer exceeded its reserved capacity.")

    def _close(self) -> None:
        budget = self._budget
        with budget._lock:
            if not self._closed and self._remaining is not None:
                budget._reserved -= self._remaining
            self._closed = True
