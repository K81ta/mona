"""Machine-readable diagnostic identifiers shared by every adapter."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from mona.contracts._projection import validate_public_text
from mona.core.canonical import ValidationError, fields, text


class ErrorCode(StrEnum):
    INVALID_ARGUMENT = "invalid_argument"
    INVALID_INTENT = "invalid_intent"
    INVALID_SNAPSHOT = "invalid_snapshot"
    UNSUPPORTED_SCHEMA = "unsupported_schema"
    UNSUPPORTED_PROVIDER = "unsupported_provider"
    IDENTITY_MISMATCH = "identity_mismatch"
    INVALID_PATH = "invalid_path"
    INVALID_BINDING = "invalid_binding"
    INVALID_SELECTION = "invalid_selection"
    TARGET_NOT_FOUND = "target_not_found"
    SOURCE_UNAVAILABLE = "source_unavailable"
    SOURCE_AMBIGUOUS = "source_ambiguous"
    SOURCE_CHANGED = "source_changed"
    SOURCE_UNVERIFIED = "source_unverified"
    RESOLUTION_INCOMPLETE = "resolution_incomplete"
    UNPINNED_INPUT = "unpinned_input"
    CONTENT_MISSING = "content_missing"
    CONTENT_MISMATCH = "content_mismatch"
    CONTENT_CHANGE_REQUIRES_APPROVAL = "content_change_requires_approval"
    LOCAL_CONTENT_REQUIRED = "local_content_required"
    PATH_CONFLICT = "path_conflict"
    OWNERSHIP_UNKNOWN = "ownership_unknown"
    LAST_KNOWN_COPY = "last_known_copy"
    PRIVACY_RESTRICTION = "privacy_restriction"
    CACHE_CORRUPT = "cache_corrupt"
    POOL_UNTRUSTED = "pool_untrusted"
    OFFLINE = "offline"
    DOWNLOAD_DISABLED = "download_disabled"
    COPY_DISABLED = "copy_disabled"
    BUDGET_EXCEEDED = "budget_exceeded"
    UNKNOWN_SIZE = "unknown_size"
    TRANSFER_FAILED = "transfer_failed"
    TRANSFER_INTERRUPTED = "transfer_interrupted"
    INTERRUPTED = "interrupted"
    TRANSFER_REPRESENTATION_CHANGED = "transfer_representation_changed"
    APPROVAL_REQUIRED = "approval_required"
    APPROVAL_MISMATCH = "approval_mismatch"
    PROJECT_CHANGED = "project_changed"
    TRANSACTION_CONFLICT = "transaction_conflict"
    RECOVERY_REQUIRED = "recovery_required"
    PENDING_MISSING = "pending_missing"
    PENDING_CONFLICT = "pending_conflict"
    IMPORT_CONFLICT = "import_conflict"
    IMPORT_BASE_MISSING = "import_base_missing"
    PUBLIC_RESTORE_FAILED = "public_restore_failed"
    PERMISSION_DENIED = "permission_denied"
    IO_ERROR = "io_error"
    INTERNAL_ERROR = "internal_error"


class Severity(StrEnum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class Diagnostic:
    """A safe user-facing diagnostic. Do not insert raw exception strings."""

    code: ErrorCode
    message: str
    severity: Severity = Severity.ERROR
    logical_input_id: str | None = None
    request_key: str | None = None
    retryable: bool | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.code, ErrorCode) or not isinstance(self.severity, Severity):
            raise ValidationError("Invalid diagnostic code or severity")
        validate_public_text(text(self.message))
        for value in (self.logical_input_id, self.request_key):
            if value is not None:
                validate_public_text(text(value))
        if self.retryable is not None and not isinstance(self.retryable, bool):
            raise ValidationError("retryable must be a boolean or null")

    def to_dict(self) -> dict[str, str | bool | None]:
        return {
            "code": self.code.value,
            "message": self.message,
            "severity": self.severity.value,
            "logical_input_id": self.logical_input_id,
            "request_key": self.request_key,
            "retryable": self.retryable,
        }

    @classmethod
    def from_dict(cls, value: object) -> Diagnostic:
        wire = fields(value, {"code", "message", "severity", "logical_input_id", "request_key", "retryable"})
        try:
            code = ErrorCode(wire["code"])
            severity = Severity(wire["severity"])
        except (TypeError, ValueError) as exc:
            raise ValidationError("Invalid diagnostic code or severity") from exc
        return cls(code, wire["message"], severity, wire["logical_input_id"], wire["request_key"], wire["retryable"])


class OperationError(Exception):
    """Fail a port operation with a sanitized structured diagnostic."""

    def __init__(self, diagnostic: Diagnostic) -> None:
        self.diagnostic = diagnostic
        super().__init__(diagnostic.message)
