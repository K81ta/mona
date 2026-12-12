"""Shared outcomes for the human and machine-readable command renderers."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from mona.contracts.cli import ChangeDelta, OperationStatus
from mona.contracts.common import JsonObject
from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError


@dataclass(frozen=True, slots=True)
class Result:
    data: JsonObject = field(default_factory=dict)
    message: str = ""
    status: OperationStatus = OperationStatus.SUCCESS
    diagnostics: tuple[Diagnostic, ...] = ()
    next_steps: tuple[str, ...] = ()
    delta: ChangeDelta | None = None
    items: Sequence[JsonObject] | None = None
    tsv: str | None = None
    show_items: bool = False
    cursor_scope: str | None = None


def error(
    code: ErrorCode,
    message: str,
    *,
    retryable: bool | None = None,
    logical_input_id: str | None = None,
) -> OperationError:
    return OperationError(
        Diagnostic(
            code, message, logical_input_id=logical_input_id, retryable=retryable
        )
    )
