"""Persist an explicit CLI result and page through it without rerunning an operation."""

from __future__ import annotations

import os
import stat
from hashlib import sha256
from pathlib import Path

from mona.contracts.cli import CliEnvelope, dumps_envelope, loads_envelope
from mona.contracts.diagnostics import ErrorCode
from mona.core.canonical import ValidationError, placement_path
from mona.storage.locks import atomic_write, directory_fd

from .context import absolute
from .result import Result, error


def destination(value: str) -> Path:
    path = absolute(value)
    try:
        placement_path(path.name)
        if path.name.casefold().endswith(".mona.json") or any(
            part.casefold() in {".mona", ".git"}
            or part.casefold().startswith(".mona-stage-")
            for part in path.parts[1:-1]
        ):
            raise ValidationError("Reserved metadata path")
    except ValidationError:
        raise error(
            ErrorCode.INVALID_PATH,
            "The report destination is a protected or invalid path.",
        ) from None
    with directory_fd(path.parent) as parent:
        try:
            os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return path
        raise error(ErrorCode.PATH_CONFLICT, "The report destination already exists.")


def save(path: Path, envelope: CliEnvelope) -> None:
    atomic_write(path, dumps_envelope(envelope).encode("utf-8"))


def _read(path: Path) -> bytes:
    with directory_fd(path.parent) as parent:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(path.name, flags, dir_fd=parent)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise error(
                    ErrorCode.INVALID_PATH, "A saved report must be a regular file."
                )
            with os.fdopen(fd, "rb", closefd=False) as report:
                return report.read()
        finally:
            os.close(fd)


def inspect(value: str, section: str) -> Result:
    wire = _read(absolute(value))
    try:
        report = loads_envelope(wire)
        if (
            report.summary.get("report_complete") is not True
            or report.summary.get("diagnostic_count") != len(report.diagnostics)
            or report.summary.get("diagnostics_truncated") is not False
            or (
                report.details is not None
                and (
                    report.details.next_cursor is not None
                    or report.summary.get("detail_count") != len(report.details.items)
                )
            )
            or (
                report.delta is not None
                and (
                    report.summary.get("changes_truncated") is not False
                    or report.summary.get("delta_change_count")
                    != len(report.delta.changes)
                )
            )
        ):
            raise ValidationError("Incomplete report")
    except ValidationError:
        raise error(
            ErrorCode.INVALID_ARGUMENT, "Use a complete saved mona CLI report."
        ) from None
    if section == "diagnostics":
        rows = tuple(diagnostic.to_dict() for diagnostic in report.diagnostics)
    elif section == "changes":
        rows = report.delta.changes if report.delta is not None else ()
    else:
        rows = report.details.items if report.details is not None else ()
    return Result(
        {
            "reported_operation": report.operation.value,
            "reported_status": report.status.value,
            "reported_exit_code": int(report.exit_status),
            "section": section,
        },
        f"{len(rows)} row(s) in the saved {section}.",
        items=rows,
        show_items=True,
        cursor_scope=f"report:{section}:{sha256(wire).hexdigest()}",
    )
