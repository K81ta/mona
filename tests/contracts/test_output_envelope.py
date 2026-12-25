import json
from pathlib import Path

import pytest

from mona.contracts.cli import (
    ChangeDelta,
    CliEnvelope,
    DetailPage,
    ExitStatus,
    Operation,
    OperationStatus,
    dumps_envelope,
    loads_envelope,
)
from mona.contracts.diagnostics import Diagnostic, ErrorCode, Severity
from mona.core.canonical import ValidationError


def test_cli_output_round_trip_preserves_unknown_zero_and_details():
    envelope = CliEnvelope(
        operation=Operation.SYNC,
        status=OperationStatus.PARTIAL,
        summary={"completed": 0, "remaining": None, "label": "参照"},
        details=DetailPage(({"logical_input_id": "file-A"},), "next-page"),
        delta=ChangeDelta({"available": None}, {"available": 0}, ({"status": "unplaced"},)),
        diagnostics=(Diagnostic(
            ErrorCode.DOWNLOAD_DISABLED, "New downloads are disabled",
            Severity.ERROR, logical_input_id="file-A", request_key="reads", retryable=False,
        ),),
    )
    payload = dumps_envelope(envelope)
    assert payload.endswith("\n")
    assert payload.count("\n") == 1
    assert json.loads(payload)["schema"] == "mona.cli/1"
    assert json.loads(payload)["summary"] == {"completed": 0, "remaining": None, "label": "参照"}
    assert loads_envelope(payload.encode("utf-8")) == envelope
    assert loads_envelope(payload).exit_status == ExitStatus.PARTIAL


@pytest.mark.parametrize(
    ("status", "severity", "code", "expected_exit"),
    [
        (OperationStatus.SUCCESS, None, None, 0),
        (OperationStatus.FAILED, Severity.ERROR, ErrorCode.OWNERSHIP_UNKNOWN, 1),
        (OperationStatus.FAILED, Severity.ERROR, ErrorCode.INVALID_ARGUMENT, 2),
        (OperationStatus.PARTIAL, None, None, 3),
        (OperationStatus.UNRESOLVED, Severity.WARNING, ErrorCode.SOURCE_AMBIGUOUS, 4),
        (OperationStatus.UNKNOWN, None, None, 5),
    ],
)
def test_cli_outcomes_map_to_stable_exit_statuses(status, severity, code, expected_exit):
    diagnostics = () if code is None else (Diagnostic(code, "Operation status", severity),)
    exit_status = loads_envelope(dumps_envelope(CliEnvelope(
        Operation.STATUS, status, diagnostics=diagnostics
    ))).exit_status
    assert exit_status == expected_exit


@pytest.mark.parametrize("change", [
    {"schema": "mona.cli/2"},
    {"operation": "unknown_operation"},
    {"status": "unknown_status"},
    {"diagnostics": {}},
    {"details": {"items": [None], "next_cursor": None}},
    {"delta": {"before": None, "after": None}},
    {"field": "unrecognized"},
])
def test_cli_rejects_invalid_envelope_fields(change):
    valid = CliEnvelope(Operation.STATUS, OperationStatus.SUCCESS).to_dict()
    with pytest.raises(ValidationError):
        loads_envelope(json.dumps(valid | change))


def test_cli_rejects_duplicate_keys_and_runtime_objects():
    envelope = CliEnvelope(Operation.PLAN, OperationStatus.SUCCESS)
    duplicate = dumps_envelope(envelope).replace('"summary":{}', '"summary":{"size":0,"size":1}')
    with pytest.raises(ValidationError):
        loads_envelope(duplicate)
    with pytest.raises(ValidationError):
        CliEnvelope(Operation.PLAN, OperationStatus.SUCCESS, {"path": Path("/path")})


def test_cli_requires_error_diagnostics_and_rejects_unknown_codes():
    with pytest.raises(ValidationError):
        CliEnvelope(Operation.SYNC, OperationStatus.FAILED)
    diagnostic = Diagnostic(ErrorCode.TRANSFER_FAILED, "Transfer failed")
    with pytest.raises(ValidationError):
        CliEnvelope(Operation.SYNC, OperationStatus.SUCCESS, diagnostics=(diagnostic,))
    envelope = CliEnvelope(Operation.SYNC, OperationStatus.FAILED, diagnostics=(diagnostic,))
    unknown = dumps_envelope(envelope).replace('"transfer_failed"', '"other_error"')
    with pytest.raises(ValidationError):
        loads_envelope(unknown)


@pytest.mark.parametrize("payload", [
    {"request": {"client_secret": "private"}},
    {"page": ({"Cookie": "sid=private"},)},
    {"url": "https://archive.example.org/a?X-Amz-Signature=fake"},
    {"url": "https://archive.example.org/a?token=fake"},
    {"text": "https%3A%2F%2Farchive.example.org%2Fa%3Ftoken%3Dfake"},
    {"url": "https://name:password@archive.example.org/a"},
])
def test_cli_public_projection_rejects_credentials(payload):
    with pytest.raises(ValidationError, match="omit"):
        CliEnvelope(Operation.STATUS, OperationStatus.SUCCESS, payload)


def test_cli_keeps_safe_urls_and_local_paths_but_rejects_unsafe_cursors():
    local_path = "/work/research/reads/a.fastq"
    source = "https://archive.example.org/a?version=3"
    result = CliEnvelope(
        Operation.LIST, OperationStatus.SUCCESS,
        details=DetailPage(({"path": local_path, "source": source},)),
    )
    assert loads_envelope(dumps_envelope(result)).details.items == ({"path": local_path, "source": source},)
    with pytest.raises(ValidationError):
        replace_cursor = CliEnvelope(
            Operation.LIST, OperationStatus.SUCCESS,
            details=DetailPage(next_cursor="https://archive.example.org/list?token=fake"),
        )
        dumps_envelope(replace_cursor)
    with pytest.raises(ValidationError):
        Diagnostic(ErrorCode.IO_ERROR, "Authorization: Bearer fake")
