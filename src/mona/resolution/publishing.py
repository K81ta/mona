"""Review and verify public Source rebindings without changing fixed Content."""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path

from mona.contracts._projection import validate_public_json
from mona.contracts.common import ExecutionPolicy
from mona.contracts.diagnostics import Diagnostic, ErrorCode, Severity
from mona.contracts.resolution import (
    Change,
    ChangeKind,
    FieldValue,
    PublicationPlan,
    PublicationRequest,
    PublicationResult,
    SourceRestoration,
    SourceRestorationStatus,
)
from mona.contracts.sources import ProviderRegistry
from mona.contracts.storage import Transfer
from mona.core.canonical import ValidationError, canonicalize
from mona.core.models import SOURCE_METADATA, LogicalInput, Source
from mona.core.snapshot import Snapshot
from mona.resolution.scope import select_input_ids
from mona.resolution.verification import (
    _public_policy,
    _PublicTransfers,
    _transfer_blockers,
    public_download_bytes,
    restoration_target,
)

_SNAPSHOT_METADATA = frozenset({"title", "description", "license_url", "citations"})
_REDACTIONS = _SNAPSHOT_METADATA | frozenset(f"metadata.{field}" for field in _SNAPSHOT_METADATA) | frozenset({
    "source.metadata", "bindings.label", "selections", "imports", "inputs.path", "requests.keys",
}) | frozenset(f"source.metadata.{field}" for field in SOURCE_METADATA)


@dataclass(frozen=True)
class _PreparedPublication:
    proposed: Snapshot | None
    targets: tuple[SourceRestoration, ...]
    changes: tuple[Change, ...]
    diagnostics: tuple[Diagnostic, ...]


def _redact_source(source: Source, redactions: frozenset[str]) -> Source:
    if "source.metadata" in redactions:
        return replace(source, metadata={}, geo_samples=(), geo_series_accessions=())
    metadata = {key: value for key, value in source.metadata.items() if f"source.metadata.{key}" not in redactions}
    if "read_role" not in metadata:
        metadata.pop("read_role_basis", None)
    if "read_role" not in metadata or "pair_key" not in metadata or "pair_basis" not in metadata:
        metadata.pop("pair_key", None)
        metadata.pop("pair_basis", None)
    return replace(
        source, metadata=metadata,
        geo_samples=() if "source.metadata.geo_sample" in redactions else source.geo_samples,
        geo_series_accessions=() if "source.metadata.geo_series" in redactions else source.geo_series_accessions,
    )


def _redact_snapshot(
    snapshot: Snapshot, inputs: tuple[LogicalInput, ...], redactions: frozenset[str]
) -> Snapshot:
    metadata = replace(snapshot.metadata, **{
        field: () if field == "citations" else None
        for field in _SNAPSHOT_METADATA
        if field in redactions or f"metadata.{field}" in redactions
    })
    bindings = (
        tuple(replace(binding, label=None) for binding in snapshot.bindings)
        if "bindings.label" in redactions else snapshot.bindings
    )
    requests = tuple(
        replace(request, layout=None, key=f"request-{index:06d}" if "requests.keys" in redactions else request.key)
        for index, request in enumerate(snapshot.requests, 1)
    )
    return replace(
        snapshot,
        metadata=metadata,
        inputs=inputs,
        bindings=bindings,
        requests=requests,
        selections=() if "selections" in redactions else snapshot.selections,
        imports=() if "imports" in redactions else snapshot.imports,
    )


def _prepare(request: PublicationRequest) -> _PreparedPublication:
    snapshot = request.snapshot
    selected = select_input_ids(request.scope, snapshot)
    redactions = frozenset(request.redact_metadata_fields)
    if redactions - _REDACTIONS:
        return _PreparedPublication(None, (), (), (Diagnostic(
            ErrorCode.INVALID_ARGUMENT, "Unsupported publication redaction field."
        ),))

    replacements: dict[str, tuple[Source, ...]] = {}
    diagnostics = []
    for binding in request.rebindings:
        if binding.logical_input_id not in selected:
            diagnostics.append(Diagnostic(
                ErrorCode.TARGET_NOT_FOUND, "Proposed Source rebinding is outside the publication scope."
            ))
            continue
        if binding.logical_input_id in replacements:
            diagnostics.append(Diagnostic(
                ErrorCode.SOURCE_AMBIGUOUS, "More than one rebinding was supplied for the same input.",
                logical_input_id=binding.logical_input_id,
            ))
            continue
        if not binding.sources or any(not isinstance(source, Source) or source.provider == "local"
                                      for source in binding.sources):
            diagnostics.append(Diagnostic(
                ErrorCode.INVALID_ARGUMENT, "A publication rebinding requires at least one concrete non-local Source.",
                logical_input_id=binding.logical_input_id,
            ))
            continue
        ordered = tuple(sorted(binding.sources, key=lambda source: canonicalize(source.to_dict())))
        keys = {canonicalize(source.to_dict()) for source in ordered}
        if len(keys) != len(ordered):
            diagnostics.append(Diagnostic(
                ErrorCode.SOURCE_AMBIGUOUS, "The rebinding lists a Source more than once.",
                logical_input_id=binding.logical_input_id,
            ))
            continue
        replacements[binding.logical_input_id] = ordered

    inputs = []
    changes = []
    targets = []
    for index, old in enumerate(snapshot.inputs, 1):
        content = old.content
        if content is None:
            raise ValidationError("Publication requires a fixed Content pin")
        rebound = replacements.get(old.id)
        original_sources = old.sources if rebound is None else rebound
        sanitized = {_redact_source(source, redactions) for source in original_sources}
        sources = tuple(sorted(sanitized, key=lambda source: canonicalize(source.to_dict())))
        if rebound is not None:
            rows = tuple(restoration_target(old.id, source, content) for source in sources)
            targets.extend(rows)
            diagnostics.extend(diagnostic for row in rows for diagnostic in row.diagnostics)
        if sources != old.sources:
            changes.append(Change(
                ChangeKind.SOURCE_CHANGED, "sources",
                FieldValue(True, True, [source.to_dict() for source in old.sources]),
                FieldValue(True, True, [source.to_dict() for source in sources]), logical_input_id=old.id,
            ))
        path = f"inputs/{index:06d}" if "inputs.path" in redactions else old.path
        if path != old.path:
            changes.append(Change(
                ChangeKind.PLACEMENT_CHANGED, "path", FieldValue(True, True, old.path),
                FieldValue(True, True, path), logical_input_id=old.id,
            ))
        if not any(source.checksums.get("sha256", content.sha256) != content.sha256 for source in sources):
            inputs.append(replace(old, sources=sources, path=path))

    if diagnostics:
        return _PreparedPublication(None, tuple(targets), tuple(changes), tuple(diagnostics))
    proposed = _redact_snapshot(snapshot, tuple(inputs), redactions)
    if proposed.dataset_id != snapshot.dataset_id:
        raise ValidationError("Publication must preserve Dataset identity")
    try:
        validate_public_json(proposed.to_dict())
    except ValidationError:
        return _PreparedPublication(None, tuple(targets), tuple(changes), (Diagnostic(
            ErrorCode.PRIVACY_RESTRICTION, "Review or redact unsafe data in the proposed public definition."
        ),))
    return _PreparedPublication(proposed, tuple(targets), tuple(changes), ())


class SourcePublisher:
    """Implement Publisher using a reviewed Snapshot projected entirely in memory.

    The scope limits the input IDs eligible for rebinding. The resulting
    definition retains the whole dataset. Preview shows exactly which portable
    values would be retained. Calling publish explicitly accepts that preview.
    Optional redactions apply to the entire definition:

    * title, description, license_url, citations (also prefixed by metadata.)
    * source.metadata, or source.metadata.<allowlisted snapshot Source field>
    * bindings.label, selections, imports, inputs.path, requests.keys

    Redacting paths or request names uses deterministic numeric names. Input
    IDs, Content, and Dataset-defining roles, edges and sample keys are fixed.
    Published definitions omit the source project's internal request layout rules.
    """

    def __init__(
        self, providers: ProviderRegistry, transfer: Transfer, *, staging_parent: Path | None = None
    ) -> None:
        self._pipeline = _PublicTransfers(providers, transfer, staging_parent)

    def plan(self, request: PublicationRequest, *, policy: ExecutionPolicy) -> PublicationPlan:
        review = _prepare(request)
        expected = public_download_bytes(review.targets)
        diagnostics = review.diagnostics
        if any(target.status is SourceRestorationStatus.NOT_CHECKED for target in review.targets):
            diagnostics += _transfer_blockers(_public_policy(policy), expected)
        return PublicationPlan(request, expected, review.changes, diagnostics)

    def preview(self, plan: PublicationPlan) -> Snapshot | None:
        """Return the prospective public definition for explicit disclosure review."""
        return _prepare(plan.request).proposed

    def verification_targets(self, plan: PublicationPlan) -> tuple[SourceRestoration, ...]:
        """Expose planned Sources and assumed sizes and hashes without retrieving their bodies."""
        return _prepare(plan.request).targets

    def publish(self, plan: PublicationPlan, *, policy: ExecutionPolicy) -> PublicationResult:
        current = self.plan(plan.request, policy=policy)
        if current != plan:
            return PublicationResult(None, (), (Diagnostic(
                ErrorCode.APPROVAL_MISMATCH, "Publication plan or execution policy changed."
            ),))
        review = _prepare(current.request)
        if any(diagnostic.severity is Severity.ERROR for diagnostic in current.diagnostics):
            return PublicationResult(None, review.targets, current.diagnostics)
        rows, _, issues = self._pipeline.run(review.targets, _public_policy(policy))
        if issues:
            return PublicationResult(None, rows, issues)
        if any(row.status is not SourceRestorationStatus.VERIFIED for row in rows):
            return PublicationResult(None, rows, (Diagnostic(
                ErrorCode.PUBLIC_RESTORE_FAILED, "At least one proposed public Source failed byte verification."
            ),))
        return PublicationResult(review.proposed, rows)
