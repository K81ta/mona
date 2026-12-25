"""Persist explicitly approved plans in local, private state."""

from dataclasses import asdict
from pathlib import Path

from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError
from mona.contracts.resolution import ApprovalLimits
from mona.contracts.storage import PlacementMode
from mona.core.canonical import (
    ValidationError,
    _atomic_write_at,
    canonicalize,
    digest,
    fields,
    loads,
    relative_path,
)
from mona.core.state import PlacementMethod, _read_metadata
from mona.resolution.planning import ApprovedResolutionPlan, ResolutionPlan
from mona.storage.locks import directory_fd

_SCHEMA = "mona.approved-plan/1"


class ApprovalStore:
    def __init__(self, root: Path) -> None:
        self.root = root

    def save(self, plan: ResolutionPlan, approval: ApprovedResolutionPlan) -> None:
        payload = {
            "schema": _SCHEMA,
            "approval": approval.to_dict(),
            "plan": plan.semantics.to_dict(),
            "totals": asdict(plan.totals),
        }
        name = self._name(approval.id)
        try:
            with directory_fd(self.root, create=True) as directory:
                try:
                    _atomic_write_at(directory, name, canonicalize(payload) + b"\n", overwrite=False)
                except FileExistsError:
                    # Cost forecasts may change without changing the approved operation.
                    if self._parse(_read_metadata(directory, name), approval.id) != approval:
                        raise ValidationError("Existing approval differs from the record")
        except (OSError, TypeError, ValueError) as exc:
            raise OperationError(Diagnostic(ErrorCode.IO_ERROR, "Could not save the local approval.")) from exc

    def load(self, approval_id: str) -> ApprovedResolutionPlan:
        name = self._name(approval_id)
        try:
            with directory_fd(self.root) as directory:
                return self._parse(_read_metadata(directory, name), approval_id)
        except FileNotFoundError as exc:
            raise OperationError(Diagnostic(
                ErrorCode.APPROVAL_REQUIRED, "The requested local approval does not exist.",
            )) from exc
        except (OSError, TypeError, ValueError) as exc:
            raise OperationError(Diagnostic(
                ErrorCode.APPROVAL_MISMATCH, "The local approval record is invalid.",
            )) from exc

    @staticmethod
    def _name(approval_id: str) -> str:
        prefix, marker, checksum = approval_id.rpartition(":")
        if (
            prefix != "approval:sha256" or marker != ":" or len(checksum) != 64
            or any(char not in "0123456789abcdef" for char in checksum)
        ):
            raise OperationError(Diagnostic(ErrorCode.INVALID_ARGUMENT, "Invalid approval ID."))
        return f"{checksum}.json"

    @staticmethod
    def _parse(raw: bytes | None, approval_id: str) -> ApprovedResolutionPlan:
        if raw is None:
            raise FileNotFoundError
        record = fields(loads(raw), {"schema", "approval", "plan", "totals"})
        if record["schema"] != _SCHEMA:
            raise ValidationError("Unsupported approval schema")
        allowed = fields(record["approval"], {
            "semantics_id", "limits", "placement_mode", "requested_method", "rebind_ids", "resolution_evidence_id",
        }, {"rebind_members"})
        ids = allowed["rebind_ids"]
        if not isinstance(ids, list) or not all(isinstance(item, str) for item in ids):
            raise ValidationError("Invalid approved source rebinding")
        pairs = allowed.get("rebind_members", [])
        if not isinstance(pairs, list) or any(
            not isinstance(pair, list) or len(pair) != 2 or not all(isinstance(part, str) for part in pair)
            for pair in pairs
        ):
            raise ValidationError("Invalid approved source member mapping")
        mappings = tuple((item_id, relative_path(member)) for item_id, member in pairs)
        method = allowed["requested_method"]
        approval = ApprovedResolutionPlan(
            allowed["semantics_id"],
            ApprovalLimits(**fields(allowed["limits"], {
                "max_download_bytes", "max_additional_storage_bytes", "max_temporary_bytes",
            })),
            PlacementMode(allowed["placement_mode"]),
            None if method is None else PlacementMethod(method),
            tuple(ids),
            allowed["resolution_evidence_id"],
            mappings,
        )
        if approval.id != approval_id or digest("plan", record["plan"]) != approval.semantics_id:
            raise ValidationError("Approval does not match its identity")
        return approval
