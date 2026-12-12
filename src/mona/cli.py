"""The mona entry point, with one command outcome and two renderers."""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from contextlib import nullcontext, redirect_stdout
from dataclasses import replace
from importlib.metadata import PackageNotFoundError, version
from io import StringIO

from mona.application import reports
from mona.application.arguments import (
    can_page_live,
    make_parser,
    page_request,
    parse_args,
)
from mona.application.context import Context, command_root
from mona.application.result import Result, error
from mona.contracts._projection import validate_public_text
from mona.contracts.cli import (
    CliEnvelope,
    DetailPage,
    Operation,
    OperationStatus,
    dumps_envelope,
)
from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError, Severity
from mona.core.canonical import ValidationError, canonicalize

_PREVIEW_LIMIT = 50
_INLINE_ROW_BYTES = 4096
_ROW_PREVIEW_FIELDS = (
    "comparison",
    "kind",
    "field",
    "request_key",
    "logical_input_id",
    "input_id",
    "binding_id",
    "name",
    "id",
    "path",
)

_OPERATIONS = {
    "add": "intent_edit",
    "remove": "intent_edit",
    "upstream": "inspect_upstream",
    "diff": "snapshot_compare",
}
_ENGINE = {
    "plan",
    "status",
    "sync",
    "resolve",
    "pending",
    "resume",
    "update",
    "restore",
    "repair",
    "materialize",
    "verify",
    "diff",
    "snapshot-compare",
    "upstream",
    "release",
}
_ADVANCED = {"adopt", "import", "compare-import", "publish", "verify-public"}
_STORAGE = {"inventory", "register", "rediscover", "rebuild", "cache", "pool"}
_STATUS = {
    OperationStatus.SUCCESS: "Success",
    OperationStatus.FAILED: "Failed",
    OperationStatus.PARTIAL: "Partial",
    OperationStatus.UNRESOLVED: "Unresolved",
    OperationStatus.UNKNOWN: "Unknown",
}


def _dispatch(context, args) -> Result:
    if args.command == "report":
        return reports.inspect(args.file, args.section)
    if args.command in _ENGINE:
        from mona.application.engine_commands import run
    elif args.command in _ADVANCED:
        from mona.application.advanced import run
    elif args.command in _STORAGE:
        from mona.application.storage_commands import run
    elif args.command == "catalog":
        from mona.application.catalog_commands import run
    else:
        from mona.application.project_commands import run
    return run(context, args)


def _row_preview(row: dict) -> dict:
    size = len(canonicalize(row))
    if size <= _INLINE_ROW_BYTES:
        return row
    return {
        **{
            field: row[field]
            for field in _ROW_PREVIEW_FIELDS
            if isinstance(row.get(field), str) and len(row[field]) <= 256
        },
        "row_truncated": True,
        "row_bytes": size,
    }


def _page(result: Result, args, page: tuple[str, int] | None) -> DetailPage | None:
    items = result.items
    if args is None or items is None:
        return None
    limit = getattr(args, "limit", None)
    requested = (
        getattr(args, "details", False) or page is not None or limit is not None
    )
    if not (requested or result.show_items):
        return None
    scope = result.cursor_scope or args.command
    offset = 0
    if page is not None:
        prefix, offset = page
        if prefix != scope:
            raise error(ErrorCode.INVALID_ARGUMENT, "Use a detail cursor from this command and section.")
        if offset >= len(items):
            raise error(ErrorCode.INVALID_ARGUMENT, "The detail cursor is outside the result.")
    end = offset + (limit or 100)
    may_continue = not args.save_report and can_page_live(args)
    next_cursor = f"{scope}:{end}" if may_continue and end < len(items) else None
    rows = tuple(items[offset:end])
    if not requested and result.cursor_scope is None:
        rows = tuple(_row_preview(row) for row in rows)
    return DetailPage(rows, next_cursor)


def _diagnostic_preview(result: Result) -> tuple[Diagnostic, ...]:
    diagnostics = result.diagnostics
    visible = diagnostics[:_PREVIEW_LIMIT]
    if result.status is not OperationStatus.FAILED or len(visible) == len(diagnostics):
        return visible
    errors = tuple(item for item in diagnostics if item.severity is Severity.ERROR)
    if not errors:
        return visible
    # Preserve the error that determines the exit code even if it follows warnings.
    required = next(
        (item for code in (ErrorCode.INTERRUPTED, ErrorCode.INVALID_ARGUMENT)
         for item in errors if item.code is code),
        errors[0],
    )
    return visible if required in visible else (*visible[:-1], required)


def _envelope(
    operation: Operation, result: Result, args=None, *, page=None, complete=False
) -> CliEnvelope:
    summary = dict(result.data)
    if result.next_steps:
        summary["next_steps"] = list(result.next_steps)
    if result.items is not None:
        summary["detail_count"] = len(result.items)
    diagnostics = result.diagnostics if complete else _diagnostic_preview(result)
    summary.update(
        diagnostic_count=len(result.diagnostics),
        diagnostic_counts=dict(Counter(item.code.value for item in result.diagnostics)),
        diagnostics_truncated=len(diagnostics) < len(result.diagnostics),
    )
    delta = result.delta
    if delta is not None:
        total = len(delta.changes)
        summary["delta_change_count"] = total
        if not complete:
            preview = tuple(_row_preview(row) for row in delta.changes[:_PREVIEW_LIMIT])
            delta = replace(delta, changes=preview)
            summary["changes_truncated"] = len(preview) < total or any(
                row.get("row_truncated") is True for row in preview
            )
        else:
            summary["changes_truncated"] = False
    if complete:
        summary["report_complete"] = True
        details = DetailPage(tuple(result.items)) if result.items is not None else None
    else:
        details = _page(result, args, page)
        if details is not None:
            offset = page[1] if page is not None else 0
            summary["details_truncated"] = offset + len(details.items) < len(result.items)
        if details is not None and any(
            row.get("row_truncated") is True for row in details.items
        ):
            summary["detail_rows_truncated"] = True
    return CliEnvelope(operation, result.status, summary, details, delta, diagnostics)


def _save_report(path, operation: Operation, result: Result) -> Result:
    try:
        reports.save(path, _envelope(operation, result, complete=True))
    except (OSError, ValidationError):
        diagnostic = Diagnostic(
            ErrorCode.IO_ERROR,
            "Could not save the complete operation report.",
            Severity.WARNING,
        )
        status = (
            OperationStatus.PARTIAL
            if result.status is OperationStatus.SUCCESS
            else result.status
        )
        return replace(
            result,
            data={**result.data, "report_saved": False},
            status=status,
            diagnostics=(*result.diagnostics, diagnostic),
        )
    return replace(result, data={**result.data, "report_saved": True})


def _human(envelope: CliEnvelope, result: Result) -> None:
    if result.tsv is not None:
        sys.stdout.write(result.tsv)
        if not envelope.exit_status:
            return
    output = sys.stderr if envelope.exit_status else sys.stdout
    validate_public_text(result.message)
    print(
        f"{_STATUS[result.status]}{f': {result.message}' if result.message else '.'}",
        file=output,
    )
    for diagnostic in envelope.diagnostics:
        label = (
            f" ({diagnostic.logical_input_id})" if diagnostic.logical_input_id else ""
        )
        print(f"{diagnostic.code.value}{label}: {diagnostic.message}", file=output)
    if envelope.summary.get("diagnostics_truncated"):
        print(
            f"Showing {len(envelope.diagnostics)} of {envelope.summary['diagnostic_count']} diagnostics.",
            file=output,
        )
    if envelope.details is not None:
        for row in envelope.details.items:
            print(
                "  "
                + " | ".join(
                    f"{key}={value if value is not None else 'unknown'}"
                    for key, value in row.items()
                ),
                file=output,
            )
        if envelope.details.next_cursor:
            print(f"More results: --cursor {envelope.details.next_cursor}", file=output)
        elif envelope.summary.get("details_truncated"):
            hint = (
                "Use mona report FILE --section details to continue in the saved report."
                if envelope.summary.get("report_saved")
                else "Use --save-report FILE on the original operation to retain all detail rows."
            )
            print(hint, file=output)
    for step in result.next_steps:
        print(f"Next: {step}", file=output)


def _exception(exc: Exception | KeyboardInterrupt) -> Result:
    if isinstance(exc, KeyboardInterrupt):
        diagnostic = Diagnostic(ErrorCode.INTERRUPTED, "The operation was interrupted.")
    elif isinstance(exc, OperationError):
        diagnostic = exc.diagnostic
    elif isinstance(exc, PermissionError):
        diagnostic = Diagnostic(
            ErrorCode.PERMISSION_DENIED,
            "Access to a required file or directory was denied.",
        )
    elif isinstance(exc, FileExistsError):
        diagnostic = Diagnostic(
            ErrorCode.PATH_CONFLICT, "A destination already exists."
        )
    elif isinstance(exc, FileNotFoundError):
        diagnostic = Diagnostic(
            ErrorCode.TARGET_NOT_FOUND, "A required file or directory was not found."
        )
    elif isinstance(exc, (ValidationError, argparse.ArgumentError)):
        diagnostic = Diagnostic(
            ErrorCode.INVALID_ARGUMENT,
            "An argument, selector, or input definition is invalid.",
        )
    elif isinstance(exc, OSError):
        diagnostic = Diagnostic(ErrorCode.IO_ERROR, "A filesystem operation failed.")
    else:
        diagnostic = Diagnostic(
            ErrorCode.INTERNAL_ERROR, "The command failed unexpectedly."
        )
    return Result(status=OperationStatus.FAILED, diagnostics=(diagnostic,))


def _version() -> str:
    try:
        return version("mona-biodata")
    except PackageNotFoundError:
        return "development checkout"


def main(argv=None, *, context_factory=Context) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    options = raw[: raw.index("--")] if "--" in raw else raw
    json_mode = "--json" in options
    operation = Operation.INVOCATION
    args = None
    report_path = None
    page = None
    try:
        parser = make_parser()
        help_output = StringIO()
        try:
            with redirect_stdout(help_output) if json_mode else nullcontext():
                args = parse_args(parser, raw)
        except SystemExit as exc:
            if not json_mode:
                return int(exc.code)
            result = Result({"help": help_output.getvalue()}, "Help")
        else:
            if args.version:
                current = _version()
                if not json_mode:
                    print(f"mona {current}")
                    return 0
                result = Result({"version": current}, f"mona {current}")
            elif args.command is None:
                if not json_mode:
                    parser.print_help()
                    return 0
                result = Result({"help": parser.format_help()}, "Help")
            else:
                key = _OPERATIONS.get(args.command, args.command.replace("-", "_"))
                operation = Operation(key)
                listing_format = (
                    getattr(args, "format", None) if args.command == "list" else None
                )
                json_mode |= listing_format == "json"
                if json_mode and listing_format == "tsv":
                    raise error(
                        ErrorCode.INVALID_ARGUMENT, "Select either JSON or TSV output."
                    )
                page = page_request(args)
                if args.save_report and args.command == "report":
                    raise error(
                        ErrorCode.INVALID_ARGUMENT,
                        "Report inspection cannot save another report.",
                    )
                if args.save_report:
                    report_path = reports.destination(args.save_report)
                with context_factory(command_root(args)) as context:
                    result = _dispatch(context, args)
    except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001 - CLI boundary emits sanitized failures.
        result = _exception(exc)
    try:
        if result.items is None and result.status is OperationStatus.SUCCESS and page is not None:
            raise error(ErrorCode.INVALID_ARGUMENT, "This result has no detail pages.")
        envelope = _envelope(operation, result, args, page=page)
        if report_path is not None:
            result = _save_report(report_path, operation, result)
            envelope = _envelope(operation, result, args, page=page)
        if json_mode:
            # Serialize before printing so the output is an entire valid envelope or a diagnostic.
            encoded = dumps_envelope(envelope)
        else:
            envelope.to_dict()
            _human(envelope, result)
    except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001 - CLI boundary emits sanitized failures.
        failure = _exception(exc)
        if isinstance(exc, KeyboardInterrupt):
            # Dispatch has already returned. Preserve its receipt if writing
            # or rendering the report was interrupted.
            result = replace(result, status=failure.status, message="", tsv=None,
                             diagnostics=(*result.diagnostics, *failure.diagnostics))
        else:
            result = failure
        envelope = _envelope(operation, result)
        if json_mode:
            encoded = dumps_envelope(envelope)
        else:
            _human(envelope, result)
    if json_mode:
        sys.stdout.write(encoded)
    return int(envelope.exit_status)
