"""Pipeline-independent tables derived from one adopted input definition.

The JSON projection and the UTF-8 TSV files carry the same scalar rows. TSV uses
a header, tab separation, standard CSV double-quote escaping and CRLF records.
A cell of backslash-N means JSON null. A literal string starting with a
backslash gains one extra leading backslash. Empty strings remain empty cells.
"""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass
from enum import StrEnum
from io import StringIO
from pathlib import Path
from typing import TypeAlias

from mona.contracts._projection import validate_public_json
from mona.contracts.common import InputScope
from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError, Severity
from mona.core.binding import compile_forest, effective_input_role
from mona.core.canonical import ValidationError
from mona.core.models import SOURCE_METADATA, LogicalInput, Source
from mona.core.pending import PendingResolution
from mona.core.snapshot import Snapshot
from mona.core.state import Availability, Verification, WorkspaceEntry, WorkspaceState
from mona.resolution.scope import (
    ALL_INPUTS,
    Definition,
    project_input_set,
    select_input_ids,
    workspace_observations,
)

LISTING_SCHEMA = "mona.normalized-listing/1"
Cell: TypeAlias = str | int | bool | None

_COLUMNS = {
    "definition": (
        "schema", "snapshot_id", "snapshot_id_state", "dataset_id", "dataset_id_state", "logical_inputs",
        "complete", "verified",
    ),
    "inputs": (
        "logical_input_id", "project_relative_path", "actual_path", "actual_path_state",
        "content_id", "content_state", "file_size", "sha256", "logical_role", "read_role", "read_role_state",
        "pair_binding_id", "paired_input_id", "paired_input_state", "logical_sample_id", "logical_sample_key",
        "logical_sample_key_state", "availability", "verification", "released",
    ),
    "sources": (
        "logical_input_id", "source_index", "provider", "accession", "accession_state", "distribution",
        "distribution_state", "member", "member_state", "url", "url_state",
    ),
    "source_metadata": ("logical_input_id", "source_index", "field", "value", "state"),
    "source_checksums": ("logical_input_id", "source_index", "algorithm", "digest"),
    "source_geo_origins": ("logical_input_id", "source_index", "accession_type", "accession"),
    "selections": ("name",),
    "selection_membership": ("name", "logical_input_id"),
    "bindings": ("binding_id", "kind", "ordered", "sample_key", "sample_key_state", "label", "label_state"),
    "binding_edges": ("binding_id", "position", "role", "child_type", "child_id"),
    "requests": ("request_key", "fingerprint"),
    "request_membership": ("request_key", "logical_input_id"),
    "diagnostics": ("code", "message", "severity", "logical_input_id", "request_key", "retryable"),
}
_INTEGER_COLUMNS = frozenset({"logical_inputs", "source_index", "position", "file_size"})
_BOOLEAN_COLUMNS = frozenset({"complete", "verified", "released", "ordered", "retryable"})
_MISSING = r"\N"
_READ_ROLES = frozenset({"R1", "R2", "single", "unpaired", "read", "technical"})
_REFERENCE_ROLES = frozenset({"genome", "annotation", "auxiliary", "index", "transcriptome", "dictionary"})


class ValueState(StrEnum):
    KNOWN = "known"
    UNKNOWN = "unknown"
    NOT_APPLICABLE = "not_applicable"
    NOT_ACQUIRED = "not_acquired"


def _state(value: Cell, empty: ValueState = ValueState.UNKNOWN) -> str:
    return (ValueState.KNOWN if value is not None else empty).value


@dataclass(frozen=True, slots=True)
class NormalizedTable:
    name: str
    columns: tuple[str, ...]
    rows: tuple[tuple[Cell, ...], ...]

    def to_records(self) -> list[dict[str, Cell]]:
        return [dict(zip(self.columns, row, strict=True)) for row in self.rows]

    def to_tsv(self) -> bytes:
        buffer = StringIO(newline="")
        writer = csv.writer(buffer, delimiter="\t")
        writer.writerow(self.columns)
        writer.writerows(tuple(_tsv_value(value) for value in row) for row in self.rows)
        return buffer.getvalue().encode()


def _tsv_value(value: Cell) -> str | int:
    if value is None:
        return _MISSING
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str) and value.startswith("\\"):
        return "\\" + value
    return value


def _decode_cell(column: str, wire: str) -> Cell:
    if wire == _MISSING:
        return None
    if column in _INTEGER_COLUMNS:
        try:
            return int(wire)
        except ValueError:
            raise ValidationError("Invalid integer in normalized TSV") from None
    if column in _BOOLEAN_COLUMNS:
        if wire not in {"true", "false"}:
            raise ValidationError("Invalid boolean in normalized TSV")
        return wire == "true"
    return wire[1:] if wire.startswith("\\\\") else wire


@dataclass(frozen=True, slots=True)
class NormalizedListing:
    tables: tuple[NormalizedTable, ...]

    def to_dict(self) -> dict:
        value = {"schema": LISTING_SCHEMA, "tables": {table.name: table.to_records() for table in self.tables}}
        validate_public_json(value)
        return value

    def to_json(self) -> bytes:
        return (json.dumps(self.to_dict(), ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()

    def to_tsv(self) -> dict[str, bytes]:
        self.to_dict()
        return {f"{table.name}.tsv": table.to_tsv() for table in self.tables}

    @classmethod
    def from_tsv(cls, files: dict[str, bytes]) -> NormalizedListing:
        """Decode the normalized table set while preserving absence and scalar types."""
        if files.keys() != {f"{name}.tsv" for name in _COLUMNS}:
            raise ValidationError("Normalized TSV requires all listing tables")
        tables = []
        try:
            for name, columns in _COLUMNS.items():
                reader = csv.reader(StringIO(files[f"{name}.tsv"].decode(), newline=""), delimiter="\t", strict=True)
                if tuple(next(reader, ())) != columns:
                    raise ValidationError("Invalid normalized TSV header")
                rows = []
                for row in reader:
                    if len(row) != len(columns):
                        raise ValidationError("Invalid normalized TSV row length")
                    rows.append(tuple(_decode_cell(key, value) for key, value in zip(columns, row, strict=True)))
                tables.append(NormalizedTable(name, columns, tuple(rows)))
        except (UnicodeDecodeError, csv.Error):
            raise ValidationError("Invalid normalized UTF-8 TSV") from None
        definition = tables[0].rows
        if len(definition) != 1 or definition[0][0] != LISTING_SCHEMA:
            raise ValidationError("Unsupported normalized listing schema")
        result = cls(tuple(tables))
        result.to_dict()
        return result

    @property
    def diagnostics(self) -> tuple[Diagnostic, ...]:
        table = next(table for table in self.tables if table.name == "diagnostics")
        return tuple(Diagnostic.from_dict(item) for item in table.to_records())


class IncompleteListingError(OperationError):
    """A completeness request failed. The listing keeps every selected row."""

    def __init__(self, listing: NormalizedListing) -> None:
        self.listing = listing
        super().__init__(Diagnostic(ErrorCode.RESOLUTION_INCOMPLETE, "The requested analysis listing is incomplete."))


def _source_rows(
    rows: dict[str, list[tuple[Cell, ...]]], logical_input_id: str, index: int, source: Source,
) -> None:
    coordinates = (
        value
        for data in (source.accession, source.distribution, source.member)
        for value in (data, _state(data, ValueState.NOT_APPLICABLE))
    )
    rows["sources"].append((
        logical_input_id, index, source.provider, *coordinates, source.url,
        _state(source.url, ValueState.NOT_APPLICABLE if source.provider == "local" else ValueState.UNKNOWN),
    ))
    for key in sorted(SOURCE_METADATA):
        value = source.metadata.get(key)
        empty = ValueState.NOT_APPLICABLE if source.provider == "local" else ValueState.UNKNOWN
        if key == "read_role_basis" and "read_role" not in source.metadata:
            empty = ValueState.NOT_APPLICABLE
        rows["source_metadata"].append((logical_input_id, index, key, value, _state(value, empty)))
    rows["source_checksums"].extend(
        (logical_input_id, index, algorithm, value) for algorithm, value in sorted(source.checksums.items())
    )
    rows["source_geo_origins"].extend(
        (logical_input_id, index, accession_type, accession)
        for accession_type, accessions in (("GSM", source.geo_samples), ("GSE", source.geo_series_accessions))
        for accession in accessions
    )


def _actual_path(
    entry: WorkspaceEntry | None, root: Path | None,
) -> tuple[str | None, ValueState, Availability, Verification, bool | None]:
    if entry is None:
        return None, ValueState.UNKNOWN, Availability.UNKNOWN, Verification.UNKNOWN, None
    availability = entry.availability
    verification = entry.verification
    if entry.released or availability is Availability.MISSING:
        return None, ValueState.NOT_ACQUIRED, availability, verification, entry.released
    if availability is Availability.AVAILABLE and root is not None:
        return str(root / entry.path), ValueState.KNOWN, availability, verification, entry.released
    return None, ValueState.UNKNOWN, availability, verification, entry.released


def _listing_issue(
    item: LogicalInput, path_state: ValueState, availability: Availability, verification: Verification,
    *, require_verified: bool,
) -> Diagnostic | None:
    code: ErrorCode
    message: str
    if item.content is None:
        code, message = ErrorCode.UNPINNED_INPUT, "A selected input has no pinned Content."
    elif verification is Verification.MISMATCH:
        code, message = ErrorCode.CONTENT_MISMATCH, "A selected input differs from its pinned Content."
    elif availability is Availability.CONFLICT:
        code, message = ErrorCode.PATH_CONFLICT, "A selected input has a placement conflict."
    elif path_state is not ValueState.KNOWN:
        code, message = ErrorCode.CONTENT_MISSING, "A selected input has no known usable path."
    elif require_verified and verification is not Verification.VERIFIED:
        code, message = ErrorCode.SOURCE_UNVERIFIED, "A selected input has no verified bytes."
    else:
        return None
    return Diagnostic(code, message, Severity.ERROR, logical_input_id=item.id)


def normalize_listing(
    definition: Definition,
    scope: InputScope = ALL_INPUTS,
    *,
    workspace: WorkspaceState | None = None,
    root: Path | None = None,
    require_complete: bool = False,
    require_verified: bool = False,
) -> NormalizedListing:
    """List all scoped occurrences and concrete relationships, including unavailable inputs.

    An associated Workspace entry supplies actual availability, and root converts
    its path to a usable absolute path. A Snapshot view ignores observations from
    a different Snapshot. Unknown observations remain explicit in every format.
    """
    if root is not None and (not isinstance(root, Path) or not root.is_absolute() or ".." in root.parts):
        raise ValidationError("The listing root must be an absolute normalized path")
    ids = select_input_ids(scope, definition)
    concrete = project_input_set(definition, ids)
    forest = compile_forest(concrete.bindings, concrete.inputs)
    bindings = {record.id: record for record in concrete.bindings}
    snapshot_id = definition.snapshot_id if isinstance(definition, Snapshot) else None
    dataset_id = definition.dataset_id if isinstance(definition, Snapshot) else None
    entries, _, current = workspace_observations(snapshot_id, workspace)
    if not current:
        entries = {}  # A different Snapshot provides no usable observation for this listing.
    rows: dict[str, list[tuple[Cell, ...]]] = {name: [] for name in _COLUMNS}

    for binding in sorted(concrete.bindings, key=lambda record: record.id):
        sample_key = binding.sample_key
        sample_empty = ValueState.UNKNOWN if binding.kind == "Sample" else ValueState.NOT_APPLICABLE
        rows["bindings"].append((
            binding.id, binding.kind, binding.ordered, sample_key, _state(sample_key, sample_empty),
            binding.label, _state(binding.label),
        ))
        rows["binding_edges"].extend(
            (binding.id, index if binding.ordered else None, edge.role,
             "binding" if edge.ref in bindings else "logical_input", edge.ref)
            for index, edge in enumerate(binding.children)
        )

    # In a forest, each node has at most one parent. Propagate sample ancestry
    # once, including deeply nested reusable generic groups.
    samples: dict[str, tuple[str, str | None]] = {}
    for binding in reversed(forest.postorder):
        if binding.kind == "Sample":
            samples[binding.id] = (binding.id, binding.sample_key)
        if binding.id in samples:
            for edge in binding.children:
                samples[edge.ref] = samples[binding.id]

    issues = []
    all_verified = True
    for item in sorted(concrete.inputs, key=lambda record: record.id):
        path, path_state, availability, verification, released = _actual_path(entries.get(item.id), root)
        if issue := _listing_issue(item, path_state, availability, verification, require_verified=require_verified):
            issues.append(issue)
        all_verified &= verification is Verification.VERIFIED and path_state is ValueState.KNOWN
        content = item.content
        binding_id, edge_role = forest.parents.get(item.id, (None, None))
        parent = bindings.get(binding_id)
        pair = parent is not None and parent.kind in {"Pair", "PartialPair"}
        paired_id = next((edge.ref for edge in parent.children if edge.ref != item.id), None) if pair else None
        sample_id, sample_key = samples.get(item.id, (None, None))
        role = effective_input_role(item.role, edge_role)
        read_role = role if role in _READ_ROLES else None
        read_empty = ValueState.NOT_APPLICABLE if role in _REFERENCE_ROLES else ValueState.UNKNOWN
        sample_empty = ValueState.UNKNOWN if sample_id is not None else ValueState.NOT_APPLICABLE
        rows["inputs"].append((
            item.id, item.path, path, path_state.value, content.id if content else None,
            _state(content.id if content else None, ValueState.NOT_ACQUIRED), content.size if content else None,
            content.sha256 if content else None, item.role, read_role, _state(read_role, read_empty),
            binding_id if pair else None, paired_id, _state(paired_id, ValueState.NOT_APPLICABLE),
            sample_id, sample_key, _state(sample_key, sample_empty), availability.value, verification.value, released,
        ))
        for index, source in enumerate(item.sources):
            _source_rows(rows, item.id, index, source)

    for selection in sorted(concrete.selections, key=lambda record: record.name):
        rows["selections"].append((selection.name,))
        rows["selection_membership"].extend((selection.name, member) for member in selection.members)

    if isinstance(definition, (Snapshot, PendingResolution)):
        for request in definition.requests:
            members = tuple(member for member in request.members if member in ids)
            if members or len(ids) == len(definition.inputs):
                rows["requests"].append((request.key, request.fingerprint))
                rows["request_membership"].extend((request.key, member) for member in members)

    id_empty = ValueState.NOT_ACQUIRED if isinstance(definition, PendingResolution) else ValueState.UNKNOWN
    rows["definition"].append((
        LISTING_SCHEMA, snapshot_id, _state(snapshot_id, id_empty), dataset_id, _state(dataset_id, id_empty),
        len(concrete.inputs), not issues, all_verified and not issues,
    ))
    rows["diagnostics"].extend(tuple(issue.to_dict().values()) for issue in issues)
    result = NormalizedListing(tuple(NormalizedTable(name, columns, tuple(rows[name])) for name, columns in _COLUMNS.items()))
    if (require_complete or require_verified) and issues:
        raise IncompleteListingError(result)
    return result
