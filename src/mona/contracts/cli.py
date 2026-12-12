"""Versioned machine-readable output shared by all commands."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum, StrEnum

from mona.contracts._projection import validate_public_json, validate_public_text
from mona.contracts.common import JsonObject
from mona.contracts.diagnostics import Diagnostic, ErrorCode, Severity
from mona.core.canonical import ValidationError, canonicalize, fields, loads, text
from mona.core.versions import CLI_SCHEMA


class Operation(StrEnum):
    INVOCATION = "invocation"
    INIT = "init"
    SEARCH = "search"
    INTENT_EDIT = "intent_edit"
    RESOLVE = "resolve"
    SNAPSHOT_CREATE = "snapshot_create"
    SNAPSHOT_COMPARE = "snapshot_compare"
    PLAN = "plan"
    STATUS = "status"
    SYNC = "sync"
    UPDATE = "update"
    PENDING = "pending"
    RESUME = "resume"
    CAPTURE = "capture"
    REBUILD = "rebuild"
    MATERIALIZE = "materialize"
    RESTORE = "restore"
    REPAIR = "repair"
    VERIFY = "verify"
    ADOPT = "adopt"
    SELECTION = "selection"
    BINDING = "binding"
    REDISCOVER = "rediscover"
    IMPORT = "import"
    LIST = "list"
    CATALOG = "catalog"
    REPORT = "report"
    CACHE = "cache"
    POOL = "pool"
    RELEASE = "release"
    INVENTORY = "inventory"
    REGISTER = "register"
    VERIFY_PUBLIC = "verify_public"
    INSPECT_UPSTREAM = "inspect_upstream"
    PUBLISH = "publish"
    COMPARE_IMPORT = "compare_import"


class OperationStatus(StrEnum):
    SUCCESS = "success"
    FAILED = "failed"
    PARTIAL = "partial"
    UNRESOLVED = "unresolved"
    UNKNOWN = "unknown"


class ExitStatus(IntEnum):
    SUCCESS = 0
    FAILED = 1
    INVALID_ARGUMENT = 2
    PARTIAL = 3
    UNRESOLVED = 4
    UNKNOWN = 5
    INTERRUPTED = 130


_EXIT_STATUS = {
    OperationStatus.SUCCESS: ExitStatus.SUCCESS,
    OperationStatus.FAILED: ExitStatus.FAILED,
    OperationStatus.PARTIAL: ExitStatus.PARTIAL,
    OperationStatus.UNRESOLVED: ExitStatus.UNRESOLVED,
    OperationStatus.UNKNOWN: ExitStatus.UNKNOWN,
}


def _object(value: object) -> JsonObject:
    if not isinstance(value, dict):
        raise ValidationError("Expected a JSON object")
    canonicalize(value)
    validate_public_json(value)
    return value


def _rows(value: object) -> tuple[JsonObject, ...]:
    if not isinstance(value, list):
        raise ValidationError("Expected an array of JSON objects")
    return tuple(_object(row) for row in value)


@dataclass(frozen=True, slots=True)
class DetailPage:
    """Per-entry details fetched explicitly and optionally paginated."""

    items: tuple[JsonObject, ...] = ()
    next_cursor: str | None = None

    def to_dict(self) -> JsonObject:
        if self.next_cursor is not None:
            validate_public_text(text(self.next_cursor))
        return {"items": [_object(item) for item in self.items], "next_cursor": self.next_cursor}

    @classmethod
    def from_dict(cls, value: object) -> DetailPage:
        wire = fields(value, {"items", "next_cursor"})
        cursor = wire["next_cursor"]
        if cursor is not None:
            validate_public_text(text(cursor))
        return cls(_rows(wire["items"]), cursor)


@dataclass(frozen=True, slots=True)
class ChangeDelta:
    """Before and after summaries with optional typed operation-specific rows."""

    before: JsonObject | None = None
    after: JsonObject | None = None
    changes: tuple[JsonObject, ...] = ()

    def to_dict(self) -> JsonObject:
        return {
            "before": None if self.before is None else _object(self.before),
            "after": None if self.after is None else _object(self.after),
            "changes": [_object(row) for row in self.changes],
        }

    @classmethod
    def from_dict(cls, value: object) -> ChangeDelta:
        wire = fields(value, {"before", "after", "changes"})
        before, after = wire["before"], wire["after"]
        return cls(
            None if before is None else _object(before),
            None if after is None else _object(after),
            _rows(wire["changes"]),
        )


@dataclass(frozen=True, slots=True)
class CliEnvelope:
    """One response on stdout. Progress and logs must use stderr.

    Human renderers and machine renderers consume the same operation results.
    Every JSON payload object must be constructed as a public projection.
    """

    operation: Operation
    status: OperationStatus
    summary: JsonObject = field(default_factory=dict)
    details: DetailPage | None = None
    delta: ChangeDelta | None = None
    diagnostics: tuple[Diagnostic, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.operation, Operation) or not isinstance(self.status, OperationStatus):
            raise ValidationError("Invalid CLI operation or result status")
        if self.details is not None and not isinstance(self.details, DetailPage):
            raise ValidationError("Invalid CLI detail page")
        if self.delta is not None and not isinstance(self.delta, ChangeDelta):
            raise ValidationError("Invalid CLI change delta")
        if not isinstance(self.diagnostics, tuple) or not all(
            isinstance(diagnostic, Diagnostic) for diagnostic in self.diagnostics
        ):
            raise ValidationError("Invalid CLI diagnostics")
        errors = any(diagnostic.severity is Severity.ERROR for diagnostic in self.diagnostics)
        if self.status is OperationStatus.FAILED and not errors:
            raise ValidationError("A failed CLI operation requires an error diagnostic")
        if self.status is OperationStatus.SUCCESS and errors:
            raise ValidationError("A successful CLI operation cannot include an error diagnostic")
        _object(self.summary)

    @property
    def schema(self) -> str:
        return CLI_SCHEMA

    @property
    def exit_status(self) -> ExitStatus:
        if any(
            diagnostic.code is ErrorCode.INTERRUPTED and diagnostic.severity is Severity.ERROR
            for diagnostic in self.diagnostics
        ):
            return ExitStatus.INTERRUPTED
        if self.status is OperationStatus.FAILED and any(
            diagnostic.code is ErrorCode.INVALID_ARGUMENT and diagnostic.severity is Severity.ERROR
            for diagnostic in self.diagnostics
        ):
            return ExitStatus.INVALID_ARGUMENT
        return _EXIT_STATUS[self.status]

    def to_dict(self) -> JsonObject:
        return {
            "schema": self.schema,
            "operation": self.operation.value,
            "status": self.status.value,
            "summary": _object(self.summary),
            "details": None if self.details is None else self.details.to_dict(),
            "delta": None if self.delta is None else self.delta.to_dict(),
            "diagnostics": [diagnostic.to_dict() for diagnostic in self.diagnostics],
        }

    @classmethod
    def from_dict(cls, value: object) -> CliEnvelope:
        wire = fields(value, {"schema", "operation", "status", "summary", "details", "delta", "diagnostics"})
        if wire["schema"] != CLI_SCHEMA:
            raise ValidationError("Unsupported CLI output schema")
        try:
            operation = Operation(wire["operation"])
            status = OperationStatus(wire["status"])
        except (TypeError, ValueError) as exc:
            raise ValidationError("Invalid CLI operation or result status") from exc
        diagnostics = wire["diagnostics"]
        if not isinstance(diagnostics, list):
            raise ValidationError("CLI diagnostics must be an array")
        return cls(
            operation,
            status,
            _object(wire["summary"]),
            None if wire["details"] is None else DetailPage.from_dict(wire["details"]),
            None if wire["delta"] is None else ChangeDelta.from_dict(wire["delta"]),
            tuple(Diagnostic.from_dict(item) for item in diagnostics),
        )


def dumps_envelope(envelope: CliEnvelope) -> str:
    """Serialize the only JSON document written to stdout for the operation."""
    return canonicalize(envelope.to_dict()).decode("utf-8") + "\n"


def loads_envelope(document: str | bytes) -> CliEnvelope:
    return CliEnvelope.from_dict(loads(document))
