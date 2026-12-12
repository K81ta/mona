"""Deterministic differences over caller-supplied evidence."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import replace

from mona.contracts.common import InputScope, InputSet, SelectorKind
from mona.contracts.diagnostics import Diagnostic, ErrorCode, Severity
from mona.contracts.resolution import (
    Change,
    ChangeKind,
    ChangeSet,
    Comparison,
    DiffRequest,
    FieldValue,
    ProjectView,
)
from mona.contracts.sources import (
    Distribution,
    DistributionSet,
    EvidenceBasis,
    ResolutionStatus,
    UpstreamObservation,
    UpstreamStatus,
)
from mona.contracts.storage import (
    LocatedContent,
    LookupStatus,
    MaterializationResult,
    PlacementAction,
)
from mona.core.canonical import JSONValue, ValidationError, canonicalize
from mona.core.intent import Intent, Request
from mona.core.models import (
    Content,
    LogicalInput,
    LogicalInputOrigin,
    Source,
    initial_logical_input_id,
)
from mona.core.pending import PendingResolution
from mona.core.snapshot import RequestResolution, Snapshot
from mona.core.state import (
    Availability,
    Ownership,
    PlacementMethod,
    Verification,
    WorkspaceEntry,
)

from .scope import (
    ScopeError,
    project_input_set,
    select_input_ids,
    workspace_observations,
)

_MISSING = FieldValue(known=True, present=False)
_UNKNOWN = FieldValue(known=False, present=False)
_DEFAULT_SCOPE = InputScope()


def _value(value: JSONValue) -> FieldValue:
    return FieldValue(known=True, present=True, value=value)


def _optional(value: JSONValue) -> FieldValue:
    return _MISSING if value is None else _value(value)


class _Changes:
    """Compare typed field states uniformly before emitting a classified row."""

    def __init__(self, comparison: Comparison) -> None:
        self.comparison = comparison
        self.rows: list[Change] = []
        self.diagnostics: list[Diagnostic] = []

    def add(
        self,
        kind: ChangeKind,
        field: str,
        before: FieldValue,
        after: FieldValue,
        *,
        item: str | None = None,
        request: str | None = None,
        diagnostics: tuple[Diagnostic, ...] = (),
    ) -> None:
        notes = {_diagnostic_key(diagnostic): diagnostic for diagnostic in diagnostics}
        diagnostics = tuple(notes[key] for key in sorted(notes))
        if (
            before.known == after.known
            and before.present == after.present
            and canonicalize(before.value) == canonicalize(after.value)
        ):
            self.diagnostics.extend(diagnostics)
            return
        self.rows.append(Change(kind, field, before, after, item, request, diagnostics))
        self.diagnostics.extend(diagnostics)

    def result(self) -> ChangeSet:
        def key(change: Change) -> tuple:
            return (
                change.request_key or "", change.logical_input_id or "", change.field,
                change.kind.value, change.before.known, change.before.present, canonicalize(change.before.value),
                change.after.known, change.after.present, canonicalize(change.after.value),
                tuple(sorted(_diagnostic_key(diagnostic) for diagnostic in change.diagnostics)),
            )

        rows = {key(change): change for change in self.rows}
        diagnostics = {_diagnostic_key(diagnostic): diagnostic for diagnostic in self.diagnostics}
        return ChangeSet(
            self.comparison,
            tuple(rows[key] for key in sorted(rows)),
            tuple(diagnostics[key] for key in sorted(diagnostics)),
        )


def _diagnostic_key(diagnostic: Diagnostic) -> tuple:
    return (
        diagnostic.request_key or "", diagnostic.logical_input_id or "", diagnostic.code.value,
        diagnostic.severity.value, diagnostic.message, str(diagnostic.retryable),
    )


def _note(
    code: ErrorCode,
    message: str,
    *,
    item: str | None = None,
    request: str | None = None,
    severity: Severity = Severity.WARNING,
) -> Diagnostic:
    return Diagnostic(code, message, severity, item, request)


def source_coordinates(source: Source) -> tuple[str, ...]:
    """The portable coordinates used by the core for initial Source identity."""
    if source.provider == "url":
        return (source.provider, source.url or "")
    if source.provider == "local":
        return (source.provider,)
    return (source.provider, source.accession or "", source.distribution or "", source.member or "")


class UnifiedDiffEngine:
    """Compute each independent comparison without resolving, placing, or writing."""

    def compare(
        self, request: DiffRequest, *, catalogues: tuple[DistributionSet, ...] = (),
    ) -> ChangeSet:
        changes = _Changes(request.comparison)
        try:
            if request.comparison is Comparison.INTENT_SNAPSHOT:
                _compare_intent(request, changes)
            elif request.comparison is Comparison.SNAPSHOT_SNAPSHOT:
                _compare_snapshots(request, changes)
            elif request.comparison is Comparison.SNAPSHOT_WORKSPACE:
                _compare_workspace(request, changes)
            elif request.comparison is Comparison.WORKSPACE_STORAGE:
                _compare_storage(request, changes)
            elif request.comparison is Comparison.SNAPSHOT_UPSTREAM:
                _compare_upstream(request, catalogues, changes)
        except ScopeError as exc:
            changes.diagnostics.append(exc.diagnostic)
        return changes.result()


def _required(changes: _Changes, *states: str) -> None:
    changes.diagnostics.append(
        _note(ErrorCode.INVALID_ARGUMENT, f"Comparison requires {' and '.join(states)}", severity=Severity.ERROR)
    )


def _selected(scope: InputScope, definition: Snapshot | InputSet) -> frozenset[str]:
    return select_input_ids(scope, definition)


def _compare_relationships(before: InputSet, after: InputSet, changes: _Changes) -> None:
    _compare_keyed(
        ChangeKind.SELECTION_CHANGED, "selection", {row.name: row.to_dict() for row in before.selections},
        {row.name: row.to_dict() for row in after.selections}, changes,
    )
    _compare_keyed(
        ChangeKind.BINDING_CHANGED, "binding", {row.id: row.to_dict() for row in before.bindings},
        {row.id: row.to_dict() for row in after.bindings}, changes,
    )


def _compare_keyed(
    kind: ChangeKind, field: str, before: dict[str, JSONValue], after: dict[str, JSONValue], changes: _Changes,
) -> None:
    for key in before.keys() | after.keys():
        changes.add(kind, f"{field}.{key}", _optional(before.get(key)), _optional(after.get(key)))


def _compare_snapshots(request: DiffRequest, changes: _Changes) -> None:
    before, after = request.snapshot, request.other_snapshot
    if before is None or after is None:
        _required(changes, "two Snapshots")
        return
    _compare_adopted_inputs(before, after, changes, request.scope)
    if request.scope == _DEFAULT_SCOPE:
        # Dataset identity also captures Content multiplicity and Binding semantics.
        changes.add(ChangeKind.REQUEST_CHANGED, "dataset_id", _value(before.dataset_id), _value(after.dataset_id))
        changes.add(
            ChangeKind.REQUEST_CHANGED, "snapshot_id", _value(before.snapshot_id), _value(after.snapshot_id),
        )
        changes.add(
            ChangeKind.REQUEST_CHANGED, "snapshot.metadata", _value(before.metadata.to_dict()),
            _value(after.metadata.to_dict()),
        )
        changes.add(
            ChangeKind.REQUEST_CHANGED, "snapshot.imports", _value([row.to_dict() for row in before.imports]),
            _value([row.to_dict() for row in after.imports]),
        )



def _compare_adopted_inputs(
    before: Snapshot | PendingResolution | None, after: Snapshot | PendingResolution | None,
    changes: _Changes, scope: InputScope = _DEFAULT_SCOPE,
) -> None:
    left = before if before is not None else InputSet(())
    right = after if after is not None else InputSet(())
    selected = select_input_ids(scope, left, right)
    old_set, new_set = (project_input_set(side, selected & {item.id for item in side.inputs})
                        for side in (left, right))
    old_requests, new_requests = ({row.key: row for row in getattr(side, "requests", ())} for side in (left, right))
    old_inputs, new_inputs = ({item.id: item for item in data.inputs} for data in (old_set, new_set))
    for key in old_requests.keys() | new_requests.keys():
        old, new = old_requests.get(key), new_requests.get(key)
        old_members = None if old is None else sorted(set(old.members) & selected)
        new_members = None if new is None else sorted(set(new.members) & selected)
        if scope != _DEFAULT_SCOPE and not (old_members or new_members):
            continue
        if old is None or new is None:
            kind = ChangeKind.REQUEST_ADDED if old is None else ChangeKind.REQUEST_REMOVED
        else:
            kind = ChangeKind.REQUEST_CHANGED
        changes.add(
            kind, "request.fingerprint", _optional(old.fingerprint if old else None),
            _optional(new.fingerprint if new else None), request=key,
        )
        changes.add(
            ChangeKind.MEMBERSHIP_CHANGED, "request.members", _optional(old_members),
            _optional(new_members), request=key,
        )
    for identifier in old_inputs.keys() | new_inputs.keys():
        old_input, new_input = old_inputs.get(identifier), new_inputs.get(identifier)
        if old_input is None or new_input is None:
            changes.add(
                ChangeKind.MEMBERSHIP_CHANGED, "input", _optional(old_input.to_dict() if old_input else None),
                _optional(new_input.to_dict() if new_input else None), item=identifier,
            )
            continue
        if old_input == new_input:
            continue
        for kind, field, prior, current in (
            (ChangeKind.SOURCE_CHANGED, "sources", _sources(old_input), _sources(new_input)),
            (ChangeKind.CONTENT_CHANGED, "content", _content(old_input.content), _content(new_input.content)),
            (ChangeKind.PLACEMENT_CHANGED, "path", _value(old_input.path), _value(new_input.path)),
            (ChangeKind.BINDING_CHANGED, "role", _value(old_input.role), _value(new_input.role)),
        ):
            changes.add(kind, field, prior, current, item=identifier)
    _compare_relationships(old_set, new_set, changes)


def committed_changes(
    before: ProjectView | None, after: ProjectView | None, placement: MaterializationResult | None,
) -> tuple[ChangeSet, ...]:
    """Compare only recorded definition changes and successful placement receipts."""
    groups = []
    if before is not None and after is not None and before.revision != after.revision:
        definition = _Changes(Comparison.COMMITTED_DEFINITION)
        for attr, prefix, ids in (
            ("snapshot", "snapshot", ("snapshot_id", "dataset_id")),
            ("pending", "pending", ("pending_id", "record_id")),
        ):
            old, new = getattr(before, attr), getattr(after, attr)
            for field in ids:
                definition.add(ChangeKind.DEFINITION_CHANGED, f"{prefix}.{field}",
                               _optional(getattr(old, field, None)), _optional(getattr(new, field, None)))
        old, new = before.pending or before.snapshot, after.pending or after.snapshot
        if old is not new:
            _compare_adopted_inputs(old, new, definition)
        if definition.rows:
            groups.append(definition.result())

    workspace = _Changes(Comparison.COMMITTED_WORKSPACE)
    for row in placement.placements if placement is not None else ():
        published = (
            row.action in {PlacementAction.INSTALL, PlacementAction.REPAIR}
            and row.method not in {None, PlacementMethod.REGISTERED, PlacementMethod.EXISTING}
            and row.content is not None
        )
        if published:
            value = {"path": row.path, "method": row.method.value, "content": row.content.to_dict()}
            kind = (ChangeKind.PLACEMENT_INSTALLED if row.action is PlacementAction.INSTALL
                    else ChangeKind.PLACEMENT_RESTORED)
            workspace.add(kind, "workspace.placement", _MISSING, _value(value), item=row.logical_input_id)
        if row.release_cleared or (published and row.action is PlacementAction.REPAIR):
            workspace.add(ChangeKind.PLACEMENT_RESTORED, "workspace.released",
                          _value(True), _value(False), item=row.logical_input_id)
    if workspace.rows:
        groups.append(workspace.result())
    return tuple(groups)


def _sources(item: LogicalInput) -> FieldValue:
    return _value([source.to_dict() for source in item.sources])


def _content(content: Content | None) -> FieldValue:
    return _optional(content.to_dict() if content is not None else None)


def _intent_relationships(
    intent: Intent, members: dict[str, tuple[LogicalInput, ...]], changes: _Changes,
) -> tuple[InputSet, bool]:
    inputs = {item.id: item for group in members.values() for item in group}
    selections = []
    for selection in intent.selections:
        try:
            expanded, _ = replace(intent, selections=(selection,), bindings=()).resolve_relationships(members)
        except ValidationError:
            note = _note(ErrorCode.RESOLUTION_INCOMPLETE, "Selection membership requires concrete resolution")
            changes.add(
                ChangeKind.UNRESOLVABLE, f"selection.{selection.name}", _value(selection.to_dict()),
                _UNKNOWN, diagnostics=(note,),
            )
        else:
            selections.extend(expanded)
    try:
        _, bindings = replace(intent, selections=()).resolve_relationships(members)
    except ValidationError:
        note = _note(ErrorCode.RESOLUTION_INCOMPLETE, "Binding references require concrete resolution")
        changes.add(
            ChangeKind.UNRESOLVABLE, "bindings", _value([binding.to_dict() for binding in intent.bindings]),
            _UNKNOWN, diagnostics=(note,),
        )
        return InputSet(tuple(inputs.values()), tuple(selections)), False
    return InputSet(tuple(inputs.values()), tuple(selections), bindings), True


def _compare_intent(request: DiffRequest, changes: _Changes) -> None:
    intent, snapshot = request.intent, request.snapshot
    if intent is None:
        _required(changes, "Intent")
        return
    previous = {} if snapshot is None else {row.key: row for row in snapshot.requests}
    old_inputs = {} if snapshot is None else {item.id: item for item in snapshot.inputs}
    current = {row.key: row for row in intent.requests}
    members = {
        key: tuple(old_inputs[identifier] for identifier in previous[key].members) if key in previous else ()
        for key in current
    }
    declared, known_bindings = _intent_relationships(intent, members, changes)
    old_set = InputSet(()) if snapshot is None else snapshot
    scope = request.scope
    declared_keys = previous.keys() | current.keys()
    selected = select_input_ids(scope, old_set, declared, declared_requests=declared_keys)
    request_kinds = {SelectorKind.REQUEST, SelectorKind.INPUT}
    explicitly_included = {row.value for row in scope.include if row.kind in request_kinds}
    explicitly_excluded = {row.value for row in scope.exclude if row.kind in request_kinds}
    for key in declared_keys:
        old, new = previous.get(key), current.get(key)
        if old is not None and old.members:
            if not selected.intersection(old.members):
                continue
        elif key in explicitly_excluded or not (scope.all_inputs or key in explicitly_included):
            continue
        if old is None or new is None:
            kind = ChangeKind.REQUEST_ADDED if old is None else ChangeKind.REQUEST_REMOVED
            changes.add(
                kind, "request", _optional(old.to_dict() if old else None),
                _optional(new.to_dict() if new else None), request=key,
            )
            continue
        changes.add(ChangeKind.REQUEST_CHANGED, "request.fingerprint", _value(old.fingerprint),
                    _value(new.fingerprint), request=key)
        if old.fingerprint != new.fingerprint:
            for item in members[key]:
                if item.id in selected:
                    _compare_intent_member(new, old.fingerprint, item, changes)

    prior = project_input_set(old_set, selected & old_inputs.keys())
    updated = project_input_set(declared, selected & {item.id for item in declared.inputs})
    unresolved_selections = {
        row.field.removeprefix("selection.") for row in changes.rows
        if row.kind is ChangeKind.UNRESOLVABLE and row.field.startswith("selection.")
    }
    # A provisional expansion can fail while the Intent still refers to the
    # Selection or Binding. Do not report that as a definite removal.
    _compare_keyed(
        ChangeKind.SELECTION_CHANGED, "selection",
        {row.name: row.to_dict() for row in prior.selections if row.name not in unresolved_selections},
        {row.name: row.to_dict() for row in updated.selections}, changes,
    )
    if known_bindings:
        _compare_keyed(
            ChangeKind.BINDING_CHANGED, "binding", {row.id: row.to_dict() for row in prior.bindings},
            {row.id: row.to_dict() for row in updated.bindings}, changes,
        )


def _archive_source_compatible(source: Source, request: Request) -> bool:
    if source.provider in {"local", "url"}:
        return False
    provider, requested_provider = (_provider_family(value) for value in (source.provider, request.provider))
    metadata = source.metadata
    accessions = {source.accession, *source.geo_samples, *source.geo_series_accessions, *(metadata.get(key) for key in (
        "geo_series", "geo_sample", "archive_sample", "biosample", "bioproject", "experiment",
        "run", "assembly", "assembly_accession", "concept_accession",
    ))}
    reads_providers = {"ena", "ncbi-sra", "geo-reads", "reads"}
    if provider != requested_provider and (
        not {provider, requested_provider} <= reads_providers or request.accession is None
    ):
        return False
    return (
        (request.accession is None or request.accession in accessions)
        and (request.distribution is None or (
            request.distribution.replace("_", "-") == (source.distribution or "").replace("_", "-")
        ))
        and (request.release is None or request.release in {metadata.get("release"), metadata.get("version")})
        and (request.assembly is None or request.assembly in {metadata.get("assembly"), metadata.get("assembly_accession")})
    )


def _provider_family(provider: str) -> str:
    normalized = provider.replace("_", "-")
    return {
        "sra": "ncbi-sra", "ncbi-reads": "ncbi-sra", "geo": "geo-reads",
        "geo-supplement": "geo-supplementary", "geo-supp": "geo-supplementary",
    }.get(normalized, normalized)


def _same_request_source(request: Request, prior_fingerprint: str, item: LogicalInput) -> bool:
    if request.provider == "url":
        return any(source.provider == "url" and source.url == request.url for source in item.sources)
    if request.provider == "local":
        if not any(source.provider == "local" for source in item.sources):
            return False
        # A candidate is evidence only when it hashes to the exact former
        # Request. This covers layout edits of an already relocated local file.
        directory, separator, _ = item.path.rpartition("/")
        layouts = [(None, None), (item.path, None)]
        if separator:
            layouts.append((None, directory))
        checksums = [request.expected_checksums, {}]
        if item.content is not None:
            checksums.append({"sha256": item.content.sha256})
        return any(
            replace(request, output=output, placement=placement, expected_checksums=checksum).fingerprint
            == prior_fingerprint
            for output, placement in layouts for checksum in checksums
        )
    if request.provider == "snapshot":
        return False
    return any(_archive_source_compatible(source, request) for source in item.sources)


def _compare_intent_member(request: Request, prior_fingerprint: str, item: LogicalInput, changes: _Changes) -> None:
    identifier, key = item.id, request.key
    if request.output is not None:
        changes.add(ChangeKind.PLACEMENT_CHANGED, "path", _value(item.path), _value(request.output),
                    item=identifier, request=key)
    elif request.placement is not None and not item.path.startswith(request.placement + "/"):
        changes.add(ChangeKind.PLACEMENT_CHANGED, "path.prefix", _value(item.path), _value(request.placement),
                    item=identifier, request=key)
    expected = request.expected_checksums.get("sha256")
    pinned = item.content
    if pinned is not None and expected is not None and expected != pinned.sha256:
        diagnostic = _note(
            ErrorCode.CONTENT_CHANGE_REQUIRES_APPROVAL, "Intent SHA-256 differs from fixed Content",
            item=identifier, request=key,
        )
        changes.add(
            ChangeKind.CONTENT_CHANGED, "content.sha256", _value(pinned.sha256), _value(expected),
            item=identifier, request=key, diagnostics=(diagnostic,),
        )
    if _same_request_source(request, prior_fingerprint, item):
        _known_selector_conflict(request, item, changes)
        return
    coordinates = request.to_dict()
    proven_expectation = pinned is not None and expected == pinned.sha256
    changes.add(
        ChangeKind.SOURCE_CHANGED, "sources", _sources(item), _value(coordinates),
        item=identifier, request=key, diagnostics=(_note(
            ErrorCode.SOURCE_UNVERIFIED, "New Source has no verified correspondence to fixed Content",
            item=identifier, request=key,
        ),),
    )
    if not proven_expectation and expected is None:
        diagnostic = _note(
            ErrorCode.SOURCE_AMBIGUOUS,
            "Intent edit does not establish whether to retain or revise fixed Content",
            item=identifier, request=key, severity=Severity.ERROR,
        )
        changes.add(ChangeKind.UNRESOLVABLE, "source_correspondence", _sources(item), _UNKNOWN,
                    item=identifier, request=key, diagnostics=(diagnostic,))


def _known_selector_conflict(request: Request, item: LogicalInput, changes: _Changes) -> None:
    if request.provider in {"local", "url", "snapshot"}:
        return
    sources = tuple(source for source in item.sources if _archive_source_compatible(source, request))
    members = {source.member for source in sources if source.member}
    runs = {source.metadata["run"] for source in sources if "run" in source.metadata}
    runs.update(
        source.accession for source in sources if source.accession and re.fullmatch(r"[SED]RR\d+", source.accession)
    )
    samples = {source.metadata.get(key) for source in sources
               for key in ("geo_sample", "archive_sample", "biosample")} - {None}
    samples.update(sample for source in sources for sample in source.geo_samples)
    for field, before, selected in (
        ("members", members, request.members), ("runs", runs, request.runs), ("samples", samples, request.samples),
    ):
        if before and selected and before.isdisjoint(selected):
            changes.add(
                ChangeKind.MEMBERSHIP_CHANGED, f"request.{field}", _value(sorted(before)), _value(sorted(selected)),
                item=item.id, request=request.key,
            )


def _compare_workspace(request: DiffRequest, changes: _Changes) -> None:
    snapshot, state = request.snapshot, request.workspace
    if snapshot is None:
        _required(changes, "Snapshot")
        return
    selected = _selected(request.scope, snapshot)
    entries, observed, current = workspace_observations(snapshot.snapshot_id, state)
    if state is not None and state.snapshot_id is not None and not current:
        changes.add(
            ChangeKind.UNRESOLVABLE, "workspace.snapshot_id", _value(snapshot.snapshot_id),
            _value(state.snapshot_id), diagnostics=(_note(
                ErrorCode.PROJECT_CHANGED, "Workspace observations refer to another Snapshot",
            ),),
        )
    for item in snapshot.inputs:
        if item.id in selected:
            _compare_placement(item, entries.get(item.id), observed, current, changes)
    if request.scope == _DEFAULT_SCOPE:
        expected = {item.id for item in snapshot.inputs}
        for identifier in entries.keys() - expected:
            changes.add(
                ChangeKind.WORKSPACE_MISMATCH, "workspace.entry", _MISSING,
                _value({"path": entries[identifier].path}), item=identifier,
            )


def _compare_placement(
    item: LogicalInput, entry: WorkspaceEntry | None, observed: bool, current: bool, changes: _Changes,
) -> None:
    if entry is None:
        if observed:
            changes.add(ChangeKind.NOT_MATERIALIZED, "workspace.path", _value(item.path), _MISSING, item=item.id)
        else:
            diagnostic = _note(ErrorCode.RESOLUTION_INCOMPLETE, "Workspace was not inspected", item=item.id)
            changes.add(ChangeKind.UNRESOLVABLE, "workspace.path", _value(item.path), _UNKNOWN,
                        item=item.id, diagnostics=(diagnostic,))
        return
    if entry.released and entry.path == item.path:
        changes.add(ChangeKind.RELEASED, "workspace.released", _value(False), _value(True), item=item.id)
        return
    changes.add(ChangeKind.WORKSPACE_MISMATCH, "workspace.path", _value(item.path), _value(entry.path), item=item.id)
    if entry.availability is Availability.MISSING:
        changes.add(ChangeKind.NOT_MATERIALIZED, "workspace.availability", _value(Availability.AVAILABLE.value),
                    _value(entry.availability.value), item=item.id)
    elif entry.availability is Availability.CONFLICT:
        diagnostic = _note(
            ErrorCode.PATH_CONFLICT, "Workspace destination is occupied by a conflicting object",
            item=item.id, severity=Severity.ERROR,
        )
        changes.add(ChangeKind.CONFLICT, "workspace.availability", _value(Availability.AVAILABLE.value),
                    _value(entry.availability.value), item=item.id, diagnostics=(diagnostic,))
    elif entry.availability is Availability.UNKNOWN:
        diagnostic = _note(ErrorCode.RESOLUTION_INCOMPLETE, "Workspace availability is unknown", item=item.id)
        changes.add(ChangeKind.UNRESOLVABLE, "workspace.availability", _value(Availability.AVAILABLE.value),
                    _UNKNOWN, item=item.id, diagnostics=(diagnostic,))
    elif not current or entry.verification in {Verification.NOT_CHECKED, Verification.UNKNOWN}:
        diagnostic = _note(ErrorCode.SOURCE_UNVERIFIED, "Workspace bytes were not verified against this pin",
                           item=item.id)
        actual = _value(entry.verification.value) if current and entry.verification is Verification.NOT_CHECKED else _UNKNOWN
        changes.add(ChangeKind.UNRESOLVABLE, "workspace.verification", _value(Verification.VERIFIED.value),
                    actual, item=item.id, diagnostics=(diagnostic,))
    elif entry.verification is Verification.MISMATCH:
        diagnostic = _note(ErrorCode.CONTENT_MISMATCH, "Workspace bytes differ from fixed Content", item=item.id)
        notes = (diagnostic,)
        if entry.ownership is not Ownership.MONA:
            notes += (_note(ErrorCode.OWNERSHIP_UNKNOWN, "Workspace file cannot be overwritten implicitly",
                            item=item.id, severity=Severity.ERROR),)
        changes.add(ChangeKind.WORKSPACE_MISMATCH, "workspace.verification", _value(Verification.VERIFIED.value),
                    _value(entry.verification.value), item=item.id, diagnostics=notes)


def _compare_storage(request: DiffRequest, changes: _Changes) -> None:
    snapshot, state = request.snapshot, request.workspace
    if state is None and snapshot is None:
        _required(changes, "Workspace or Snapshot")
        return
    snapshot_id = snapshot.snapshot_id if snapshot is not None else state.snapshot_id if state is not None else None
    entries, _, current = workspace_observations(snapshot_id, state)
    inputs = {} if snapshot is None else {item.id: item for item in snapshot.inputs}
    definition = snapshot if snapshot is not None else InputSet(tuple(
        LogicalInput(entry.input_id, entry.path, (Source("local"),)) for entry in entries.values()
    ))
    selected = _selected(request.scope, definition)
    lookups = defaultdict(list)
    for lookup in request.reuse:
        lookups[lookup.key].append(lookup)
    for identifier in selected:
        item, entry = inputs.get(identifier), entries.get(identifier)
        if entry is not None and entry.released and (item is None or item.path == entry.path):
            changes.add(ChangeKind.RELEASED, "workspace.released", _value(False), _value(True), item=identifier)
            continue
        if entry is not None and entry.availability is Availability.CONFLICT:
            note = _note(ErrorCode.PATH_CONFLICT, "Workspace destination is occupied by a conflicting object",
                         item=identifier, severity=Severity.ERROR)
            changes.add(ChangeKind.CONFLICT, "workspace.availability", _value(Availability.AVAILABLE.value),
                        _value(Availability.CONFLICT.value), item=identifier, diagnostics=(note,))
        if (current and entry is not None and entry.availability is Availability.AVAILABLE
                and entry.verification is not Verification.MISMATCH and (item is None or item.path == entry.path)):
            continue
        pin = item.content if item else None
        relevant = list(lookups[identifier])
        if pin is not None and pin.id != identifier:
            relevant.extend(lookups[pin.id])
        locations = tuple(location for lookup in relevant for location in lookup.locations)
        notes = tuple(note for lookup in relevant for note in lookup.diagnostics)
        _compare_store_entry(identifier, item, pin, locations, notes, bool(relevant), changes)


def _compare_store_entry(
    identifier: str, item: LogicalInput | None, pin: Content | None, locations: tuple[LocatedContent, ...],
    notes: tuple[Diagnostic, ...], inspected: bool, changes: _Changes,
) -> None:
    candidates = []
    for location in locations:
        if location.status not in {LookupStatus.VERIFIED_RECORD, LookupStatus.NEEDS_VERIFICATION}:
            continue
        if pin is not None and location.content is not None and location.content != pin:
            continue
        verified = pin is not None and location.content == pin and location.status is LookupStatus.VERIFIED_RECORD
        candidates.append({
            "tier": location.tier.value,
            "status": (LookupStatus.VERIFIED_RECORD if verified else LookupStatus.NEEDS_VERIFICATION).value,
            "trusted_readonly": location.trusted_readonly,
        })
    verified = any(candidate["status"] == LookupStatus.VERIFIED_RECORD.value for candidate in candidates)
    indeterminate = (
        not inspected or any(location.status is LookupStatus.UNAVAILABLE for location in locations)
        or any(note.severity is Severity.ERROR for note in notes)
    )
    if candidates:
        candidates = {canonicalize(candidate): candidate for candidate in candidates}
        changes.add(
            ChangeKind.REUSE, "store.locations", _MISSING,
            _value({"eligible": verified, "locations": [candidates[key] for key in sorted(candidates)]}),
            item=identifier, diagnostics=notes,
        )
    elif indeterminate:
        note = _note(ErrorCode.RESOLUTION_INCOMPLETE, "Store availability could not be established", item=identifier)
        changes.add(ChangeKind.UNRESOLVABLE, "store.locations", _MISSING, _UNKNOWN,
                    item=identifier, diagnostics=(*notes, note))
    if verified:
        return
    if pin is None:
        note = _note(ErrorCode.UNPINNED_INPUT, "No fixed Content identity was supplied for store comparison",
                     item=identifier)
        changes.add(ChangeKind.UNPINNED, "content", _MISSING, _UNKNOWN, item=identifier, diagnostics=(note,))
    elif item is not None and any(source.provider != "local" for source in item.sources):
        changes.add(
            ChangeKind.DOWNLOAD, "store.transfer", _MISSING,
            _UNKNOWN if candidates or indeterminate else _value("required"), item=identifier,
        )
    else:
        note = _note(ErrorCode.LOCAL_CONTENT_REQUIRED, "Missing local Content needs separate provision",
                     item=identifier, severity=Severity.ERROR)
        changes.add(ChangeKind.UNRESOLVABLE, "store.transfer", _value(pin.id), _UNKNOWN,
                    item=identifier, diagnostics=(note,))


def _compare_upstream(
    request: DiffRequest, catalogues: tuple[DistributionSet, ...], changes: _Changes,
) -> None:
    snapshot = request.snapshot
    if snapshot is None:
        _required(changes, "Snapshot")
        return
    selected = _selected(request.scope, snapshot)
    by_source: dict[bytes, list[UpstreamObservation]] = defaultdict(list)
    for observed in request.upstream:
        by_source[canonicalize(observed.source.to_dict())].append(observed)
    for item in snapshot.inputs:
        if item.id not in selected:
            continue
        for source in item.sources:
            observations = by_source[canonicalize(source.to_dict())]
            if not observations:
                observations = [UpstreamObservation(source, UpstreamStatus.UNKNOWN)]
            for observed in observations:
                _compare_observation(item, observed, changes)
    if request.scope == _DEFAULT_SCOPE:
        records = {row.key: row for row in snapshot.requests}
        inputs = {item.id: item for item in snapshot.inputs}
        for catalogue in catalogues:
            if catalogue.request_key in records:
                _compare_catalogue(records[catalogue.request_key], inputs, catalogue, changes)


def _compare_observation(item: LogicalInput, observation: UpstreamObservation, changes: _Changes) -> None:
    status, source, current = observation.status, observation.source, observation.current
    base = _value(source.to_dict())
    now = _optional(current.source.to_dict() if current else None)
    evidence_notes = observation.diagnostics
    identifier = item.id
    if status is UpstreamStatus.DISTRIBUTION_REMOVED:
        note = _note(ErrorCode.SOURCE_UNAVAILABLE, "The fixed distribution is absent upstream", item=identifier)
        changes.add(ChangeKind.UPSTREAM_CHANGED, f"upstream.{status.value}", base, _MISSING,
                    item=identifier, diagnostics=(*evidence_notes, note))
        return
    if status is UpstreamStatus.UNKNOWN:
        note = _note(ErrorCode.SOURCE_UNVERIFIED, "Upstream evidence is inconclusive", item=identifier)
        changes.add(ChangeKind.UNRESOLVABLE, f"upstream.{status.value}", base, _UNKNOWN,
                    item=identifier, diagnostics=(*evidence_notes, note))
        return
    if status is UpstreamStatus.RELEASE_ADDED:
        changes.add(ChangeKind.UPSTREAM_CHANGED, f"upstream.{status.value}", _MISSING,
                    now if now.present else _value(status.value), item=identifier, diagnostics=evidence_notes)
        return
    changes.diagnostics.extend(evidence_notes)
    if current is not None and not _compatible_observation(observation):
        diagnostic = _note(ErrorCode.SOURCE_AMBIGUOUS, "Upstream observation refers to different concrete coordinates",
                           item=identifier)
        changes.add(ChangeKind.UNRESOLVABLE, "upstream.source", base, _UNKNOWN,
                    item=identifier, diagnostics=(*evidence_notes, diagnostic))
        return
    emitted = _observed_dimensions(item, observation, changes)
    if status is not UpstreamStatus.AVAILABLE and status not in emitted:
        # Some providers can classify a change without disclosing details such
        # as a temporary signed locator. Preserve the typed status.
        kind = ChangeKind.CONTENT_CHANGED if status is UpstreamStatus.CONTENT_CHANGED else ChangeKind.UPSTREAM_CHANGED
        changes.add(kind, f"upstream.{status.value}", base, _value(status.value),
                    item=identifier, diagnostics=evidence_notes)
    if (
        status in {UpstreamStatus.AVAILABLE, UpstreamStatus.LOCATOR_CHANGED, UpstreamStatus.METADATA_CHANGED}
        and UpstreamStatus.CONTENT_CHANGED not in emitted and not _same_current_bytes(item, observation)
    ):
        note = _note(ErrorCode.SOURCE_UNVERIFIED, "Distribution exists but current bytes are unconfirmed",
                     item=identifier)
        changes.add(ChangeKind.UNRESOLVABLE, "upstream.content", _content(item.content), _UNKNOWN,
                    item=identifier, diagnostics=(*evidence_notes, note))


def _current_checksums(observation: UpstreamObservation, *bases: EvidenceBasis) -> dict[str, str]:
    if observation.current is None:
        return {}
    values: dict[str, set[str]] = defaultdict(set)
    for checksum in observation.current.evidence.checksums:
        if checksum.basis in bases:
            values[checksum.algorithm].add(checksum.checksum)
    return {algorithm: next(iter(found)) for algorithm, found in values.items() if len(found) == 1}


def _same_current_bytes(item: LogicalInput, observation: UpstreamObservation) -> bool:
    if item.content is None or observation.current is None:
        return False
    measured = _current_checksums(observation, EvidenceBasis.MEASURED_BYTES)
    return measured.get("sha256") == item.content.sha256 and observation.current.evidence.size == item.content.size


def _compatible_observation(observation: UpstreamObservation) -> bool:
    current = observation.current
    if current is None or source_coordinates(observation.source) == source_coordinates(current.source):
        return True
    return (
        observation.status is UpstreamStatus.LOCATOR_CHANGED
        and observation.source.provider == current.source.provider == "url"
    )


def _observed_dimensions(
    item: LogicalInput, observation: UpstreamObservation, changes: _Changes,
) -> set[UpstreamStatus]:
    source, current, pin = observation.source, observation.current, item.content
    if current is None:
        return set()
    evidence = current.evidence
    emitted = set()
    if source.url != current.source.url:
        status = UpstreamStatus.LOCATOR_CHANGED
        changes.add(ChangeKind.UPSTREAM_CHANGED, f"upstream.{status.value}", _optional(source.url),
                    _optional(current.source.url), item=item.id, diagnostics=observation.diagnostics)
        emitted.add(status)
    former_source, latest_source = source.to_dict(), current.source.to_dict()
    for field in ("metadata", "geo_samples", "geo_series_accessions"):
        before, after = former_source.get(field), latest_source.get(field)
        if before != after:
            status = UpstreamStatus.METADATA_CHANGED
            changes.add(ChangeKind.UPSTREAM_CHANGED, f"upstream.{status.value}" if field == "metadata" else f"upstream.{field}",
                        _optional(before),
                        _optional(after), item=item.id, diagnostics=observation.diagnostics)
            emitted.add(status)
    declared = _current_checksums(observation, EvidenceBasis.CURRENT_UPSTREAM)
    previous = dict(source.checksums)
    if pin is not None:
        previous.setdefault("sha256", pin.sha256)
    stale = {algorithm: value for algorithm, value in previous.items()
             if algorithm in declared and declared[algorithm] != value}
    if stale:
        status = UpstreamStatus.CHECKSUM_CHANGED
        changes.add(
            ChangeKind.UPSTREAM_CHANGED, f"upstream.{status.value}", _value(stale),
            _value({algorithm: declared[algorithm] for algorithm in stale}),
            item=item.id, diagnostics=observation.diagnostics,
        )
        emitted.add(status)
    current_bsd = evidence.bsd_checksum or current.source.bsd_checksum
    if source.bsd_checksum is not None and current_bsd not in {None, source.bsd_checksum}:
        changes.add(
            ChangeKind.UPSTREAM_CHANGED, "upstream.checksum_changed.bsd", _value(source.bsd_checksum.to_dict()),
            _value(current_bsd.to_dict()), item=item.id, diagnostics=observation.diagnostics,
        )
        emitted.add(UpstreamStatus.CHECKSUM_CHANGED)
    if pin is not None and evidence.size is not None and evidence.size != pin.size:
        status = UpstreamStatus.SIZE_CHANGED
        changes.add(ChangeKind.UPSTREAM_CHANGED, f"upstream.{status.value}", _value(pin.size),
                    _value(evidence.size), item=item.id, diagnostics=observation.diagnostics)
        emitted.add(status)
    measured = _current_checksums(observation, EvidenceBasis.MEASURED_BYTES)
    if pin is not None and "sha256" in measured and (
        measured["sha256"] != pin.sha256 or evidence.size is not None and evidence.size != pin.size
    ):
        status = UpstreamStatus.CONTENT_CHANGED
        note = _note(ErrorCode.CONTENT_MISMATCH, "Measured upstream bytes differ from fixed Content", item=item.id)
        changes.add(
            ChangeKind.CONTENT_CHANGED, f"upstream.{status.value}", _content(pin),
            _value({"sha256": measured["sha256"], "size": evidence.size}), item=item.id,
            diagnostics=(*observation.diagnostics, note),
        )
        emitted.add(status)
    return emitted


def _compare_catalogue(
    pinned: RequestResolution,
    known: dict[str, LogicalInput],
    catalogue: DistributionSet,
    changes: _Changes,
) -> None:
    fixed: dict[tuple[str, ...], set[str]] = defaultdict(set)
    for identifier in pinned.members:
        for source in known[identifier].sources:
            fixed[source_coordinates(source)].add(identifier)
    current: dict[tuple[str, ...], list[Distribution]] = defaultdict(list)
    for dist in catalogue.distributions:
        current[source_coordinates(dist.source)].append(dist)
    if catalogue.status in {ResolutionStatus.COMPLETE, ResolutionStatus.PARTIAL}:
        for coordinates, distributions in current.items():
            _compare_catalogue_occurrences(
                pinned.key, coordinates, fixed.get(coordinates, set()), distributions, catalogue.diagnostics, changes,
            )
    if catalogue.status is not ResolutionStatus.COMPLETE:
        note = _note(ErrorCode.RESOLUTION_INCOMPLETE, "Upstream membership is incomplete or unavailable",
                     request=pinned.key)
        changes.add(
            ChangeKind.UNRESOLVABLE, "upstream.members",
            _value([list(coordinates) for coordinates in sorted(fixed)]), _UNKNOWN,
            request=pinned.key, diagnostics=(*catalogue.diagnostics, note),
        )
        return
    for identifier in pinned.members:
        coordinates = {source_coordinates(source) for source in known[identifier].sources}
        if coordinates.isdisjoint(current):
            changes.add(
                ChangeKind.MEMBERSHIP_CHANGED, "upstream.member_removed",
                _value([list(value) for value in sorted(coordinates)]), _MISSING,
                item=identifier, request=pinned.key, diagnostics=catalogue.diagnostics,
            )
    changes.diagnostics.extend(catalogue.diagnostics)


def _compare_catalogue_occurrences(
    key: str,
    coordinates: tuple[str, ...],
    fixed_ids: set[str],
    distributions: list[Distribution],
    diagnostics: tuple[Diagnostic, ...],
    changes: _Changes,
) -> None:
    def addition(occurrence_key: str | None) -> None:
        value = list(coordinates)
        if occurrence_key is not None:
            value.append(occurrence_key)
        changes.add(ChangeKind.MEMBERSHIP_CHANGED, "upstream.member_added", _MISSING, _value(value),
                    request=key, diagnostics=diagnostics)

    if not fixed_ids:
        for distribution in distributions:
            addition(distribution.occurrence_key)
        return
    if all(distribution.occurrence_key is None for distribution in distributions):
        return
    try:
        incoming = {
            initial_logical_input_id(LogicalInputOrigin(
                key, distribution.source, "upstream-member", distribution.occurrence_key,
            )): distribution.occurrence_key
            for distribution in distributions
        }
    except ValidationError:
        incoming = {}
    if not fixed_ids <= incoming.keys():
        # Stable IDs may have been inherited after a rebind. Source coordinates
        # alone cannot determine the correspondence of repeated occurrences.
        note = _note(ErrorCode.SOURCE_AMBIGUOUS, "Catalogue occurrence lineage does not match the fixed inputs",
                     request=key)
        changes.add(ChangeKind.UNRESOLVABLE, "upstream.member_correspondence", _value(list(coordinates)), _UNKNOWN,
                    request=key, diagnostics=(*diagnostics, note))
        return
    for identifier in incoming.keys() - fixed_ids:
        addition(incoming[identifier])
