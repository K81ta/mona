"""Load and copy scoped Snapshot definitions without transferring data bodies."""

from __future__ import annotations

import os
import stat
import unicodedata
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import replace
from pathlib import Path

from mona.contracts.common import (
    ExecutionPolicy,
    InputScope,
    SelectorKind,
    WritePurpose,
    WriteScope,
)
from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError
from mona.contracts.resolution import (
    Change,
    ChangeKind,
    FieldValue,
    ImportedDefinition,
    ImportPlan,
    ImportRequest,
    ProjectView,
    SnapshotOrigin,
    SnapshotReference,
    ThreeWayReport,
)
from mona.contracts.storage import ProjectMutation, ProjectTransaction
from mona.core.binding import Binding, project_bindings
from mona.core.canonical import ValidationError, placement_path, relative_path
from mona.core.intent import Intent, IntentBinding, IntentSelection
from mona.core.models import LogicalInput, Selection
from mona.core.snapshot import (
    ImportedInput,
    ImportRecord,
    RequestLayout,
    RequestResolution,
    Snapshot,
    SnapshotMetadata,
    import_field_fingerprint,
    loads_snapshot,
    validate_digest,
)
from mona.core.state import Availability, Verification
from mona.storage.inventory import scoped_identity, verify_scoped_file

from .git import read_git_definitions
from .pending import validate_pending
from .scope import ALL_INPUTS, project_input_set, select_input_ids
from .three_way import (
    ThreeWayDiffService,
    import_request_for_members,
    normalized_import_fields,
)

_ABSENT = FieldValue(True, False)
_DESTINATION_FIELD = "workspace.destination"


def _error(code: ErrorCode, message: str, input_id: str | None = None) -> OperationError:
    return OperationError(Diagnostic(code, message, logical_input_id=input_id))


def _validate_target(target: ProjectView) -> Intent:
    if validate_pending(target) is not None:
        raise _error(ErrorCode.PENDING_CONFLICT, "Complete or recover the pending adoption before importing")
    if target.intent is None and target.snapshot is not None:
        raise _error(ErrorCode.IMPORT_CONFLICT, "Import target Snapshot has no corresponding Intent")
    intent = target.intent or Intent()
    if target.snapshot is not None and intent.fingerprint != target.snapshot.intent_fingerprint:
        raise _error(ErrorCode.IMPORT_CONFLICT, "Import target has unresolved Intent changes")
    if target.snapshot is None and (intent.requests or intent.bindings or intent.selections):
        raise _error(ErrorCode.IMPORT_CONFLICT, "Import target has unresolved declarations and no Snapshot")
    return intent


def _paths_overlap(left: str, right: str) -> bool:
    def parts(path):
        return tuple(unicodedata.normalize("NFD", unicodedata.normalize("NFD", p).casefold()) for p in path.split("/"))

    a, b = parts(left), parts(right)
    size = min(len(a), len(b))
    return a[:size] == b[:size]


def _destination_conflict(input_id: str) -> OperationError:
    return _error(
        ErrorCode.PATH_CONFLICT,
        "An import destination contains different bytes or cannot be verified safely. Choose a different placement.",
        input_id,
    )


def _check_destinations(target: ProjectView, new: tuple[LogicalInput, ...]) -> tuple[Change, ...]:
    """Check proposed paths without placement and report verified reuse opportunities."""
    observed = []
    for item in new:
        if any(_paths_overlap(item.path, path.name) for path in target.files.protected_paths):
            raise _error(ErrorCode.PATH_CONFLICT, "Imported placement overlaps project metadata", item.id)
        assert item.content is not None
        try:
            identity = scoped_identity(target.files.root, item.path)
        except FileNotFoundError:
            continue
        except (OSError, ValidationError):
            raise _destination_conflict(item.id) from None
        if identity.size != str(item.content.size):
            raise _destination_conflict(item.id)
        observation = verify_scoped_file(target.files.root, item.path, expected=item.content)
        if observation.verification is not Verification.VERIFIED:
            raise _destination_conflict(item.id)
        value = FieldValue(True, True, item.path)
        observed.append(Change(ChangeKind.REUSE, _DESTINATION_FIELD, value, value, logical_input_id=item.id))
    if target.workspace is not None:
        occupied = tuple(entry for entry in target.workspace.entries if entry.availability in {
            Availability.AVAILABLE, Availability.CONFLICT,
        })
        for item in new:
            if any(entry.input_id != item.id and _paths_overlap(entry.path, item.path) for entry in occupied):
                raise _error(ErrorCode.PATH_CONFLICT, "Imported placement conflicts with a recorded Workspace path", item.id)
    return tuple(observed)


def _new_destinations(before: Snapshot | None, after: Snapshot) -> tuple[LogicalInput, ...]:
    previous = {item.id: item.path for item in before.inputs} if before is not None else {}
    return tuple(item for item in after.inputs if previous.get(item.id) != item.path)


def _selection_projection(request: ImportRequest, source: Snapshot, wanted: frozenset[str]) -> tuple[Selection, ...]:
    named = {selector.value for selector in request.scope.include if selector.kind is SelectorKind.SELECTION}
    fully_selected = request.scope.all_inputs and not request.scope.exclude
    result = []
    for selection in source.selections:
        members = tuple(member for member in selection.members if member in wanted)
        if fully_selected or selection.name in named or (request.scope.all_inputs and members):
            result.append(replace(selection, members=members))
    return tuple(result)


def _merge_selections(
    existing: tuple[Selection, ...], copied: tuple[Selection, ...], original: Snapshot, already: set[str],
) -> tuple[Selection, ...]:
    result = {selection.name: selection for selection in existing}
    source_selections = {selection.name: selection for selection in original.selections}
    for selection in copied:
        local = result.get(selection.name)
        if local is None or local == selection:
            result[selection.name] = selection
            continue
        previous = set(source_selections[selection.name].members) & already
        if previous and set(local.members) == previous:
            result[selection.name] = Selection(selection.name, tuple(set(local.members) | set(selection.members)))
        else:
            raise _error(ErrorCode.IMPORT_CONFLICT, "Imported Selection name conflicts with the existing definition")
    return tuple(result.values())


def _merge_bindings(
    existing: tuple[Binding, ...], source: Snapshot, already: set[str], new: set[str],
) -> tuple[Binding, ...]:
    result = {item.id: item for item in existing}
    if not new:
        return tuple(result.values())
    previous = {item.id: item for item in project_bindings(source.bindings, source.inputs, already)}
    for binding in project_bindings(source.bindings, source.inputs, already | new):
        before = previous.get(binding.id)
        if binding == before:
            continue
        local = result.get(binding.id)
        if local == before or local == binding:
            result[binding.id] = binding
        else:
            raise _error(ErrorCode.IMPORT_CONFLICT, "Imported Binding name conflicts with the existing definition")
    return tuple(result.values())


def _base_record(
    previous: tuple[ImportRecord, ...], source: ImportedDefinition, new: set[str], selections: tuple[Selection, ...],
) -> tuple[ImportRecord, ...]:
    snapshot_id = source.snapshot.snapshot_id
    repository = source.reference.repository
    url = repository if source.resolved_commit and repository and "://" in repository else None
    commit = source.resolved_commit
    matching = tuple(record for record in previous if (record.snapshot_id, record.url, record.commit) == (
        snapshot_id, url, commit,
    ))
    if not new and not matching:
        return previous
    records = [record for record in previous if record not in matching]
    known = {member.target_input_id: member for record in matching for member in record.members}
    fields = normalized_import_fields(source.snapshot, {m.source_input_id for m in known.values()} | new)
    local_membership = defaultdict(set)
    for selection in selections:
        for member in selection.members:
            local_membership[member].add(selection.name)

    def keeps_membership(source_id, target_id):
        return set(fields[source_id]["selections"]) <= local_membership[target_id]

    members = []
    for record in matching:
        for member in record.members:
            fingerprints = dict(member.fingerprints)
            if member.source_input_id in fields:
                fingerprints["bindings"] = import_field_fingerprint("bindings", fields[member.source_input_id]["bindings"])
                if keeps_membership(member.source_input_id, member.target_input_id):
                    fingerprints["selections"] = import_field_fingerprint("selections", fields[member.source_input_id]["selections"])
            members.append(replace(member, fingerprints=fingerprints))
    members.extend(ImportedInput(source_id, source_id, {
        name: import_field_fingerprint(name, value) for name, value in fields[source_id].items()
        if name != "selections" or keeps_membership(source_id, source_id)
    }) for source_id in sorted(new))
    records.append(ImportRecord(snapshot_id, tuple(members), url, commit))
    return tuple(records)


def _merge_intent_relationships(
    intent: Intent, before: Snapshot | None, selections: tuple[Selection, ...], bindings: tuple[Binding, ...],
) -> Intent:
    old_selections = {item.name: item for item in before.selections} if before else {}
    old_bindings = {item.id: item for item in before.bindings} if before else {}
    for selection in selections:
        if selection != old_selections.get(selection.name):
            intent = intent.with_selection(IntentSelection(selection.name, selection.members))
    for binding in bindings:
        if binding != old_bindings.get(binding.id):
            intent = intent.with_binding(IntentBinding.from_dict(binding.to_dict()))
    return intent


def _build(
    request: ImportRequest, source: ImportedDefinition, placements: Mapping[str, str],
) -> tuple[Intent, Snapshot, tuple[Change, ...]]:
    target = request.target
    intent = _validate_target(target)
    before = target.snapshot
    original = source.snapshot
    wanted = select_input_ids(request.scope, original)
    if not placements.keys() <= wanted:
        raise _error(ErrorCode.INVALID_ARGUMENT, "A placement override refers to an input outside the import scope")
    prefix = placement_path(request.placement_prefix) if request.placement_prefix is not None else None
    for value in placements.values():
        placement_path(value)
    projected = project_input_set(original, wanted)
    existing = {item.id: item for item in before.inputs} if before else {}
    imported = {member.target_input_id: (record, member) for record in (before.imports if before else ())
                for member in record.members}
    already = {
        target_id for target_id, (record, member) in imported.items()
        if record.snapshot_id == original.snapshot_id and member.source_input_id == target_id
    }
    new = []
    adopted_paths = {}
    for original_item in projected.inputs:
        input_id = original_item.id
        path = placements.get(input_id, f"{prefix}/{original_item.path}" if prefix else original_item.path)
        item = replace(original_item, path=path)
        local = existing.get(input_id)
        if input_id in already:
            if (input_id in placements or prefix is not None) and local.path != path:
                raise _error(ErrorCode.IMPORT_CONFLICT, "Existing import uses a different placement", input_id)
            continue
        if local is not None and (local != item or input_id in imported):
            raise _error(ErrorCode.IMPORT_CONFLICT, "Imported logical input conflicts with an existing definition", input_id)
        adopted_paths[input_id] = path
        if local is None:
            new.append(item)
    newly_recorded = set(adopted_paths)
    selections = _merge_selections(
        before.selections if before else (), _selection_projection(request, original, wanted), original, already,
    )
    bindings = _merge_bindings(before.bindings if before else (), original, already, newly_recorded)
    requests = before.requests if before else ()
    if newly_recorded:
        url = source.reference.repository
        if not (source.resolved_commit and url and "://" in url):
            url = None
        declaration = import_request_for_members(
            original.snapshot_id, newly_recorded, target_filename=target.files.snapshot, url=url,
            commit=source.resolved_commit if url else None, path=source.reference.path if url else None,
        )
        if any(item.key == declaration.key for item in intent.requests):
            raise _error(ErrorCode.IMPORT_CONFLICT, "Imported request key conflicts with the existing declaration")
        intent = intent.with_request(declaration)
        requests += (RequestResolution(declaration.key, declaration.fingerprint, tuple(newly_recorded),
                                       RequestLayout(adopted_paths)),)
    intent = _merge_intent_relationships(intent, before, selections, bindings)
    full = request.scope.all_inputs and not request.scope.exclude
    metadata = before.metadata if before else (
        original.metadata if full else SnapshotMetadata(license_url=original.metadata.license_url)
    )
    try:
        definition = Snapshot(
            tuple(existing.values()) + tuple(new), requests, intent.fingerprint, selections, bindings, metadata,
            _base_record(before.imports if before else (), source, newly_recorded, selections),
        )
    except ValidationError as exc:
        if "placement path" in str(exc):
            raise _error(ErrorCode.PATH_CONFLICT, "Imported placement overlaps an existing input path") from None
        raise
    changes = _import_changes(before, definition)
    return intent, definition, changes


def _import_changes(before: Snapshot | None, after: Snapshot) -> tuple[Change, ...]:
    changes = []
    input_ids = {item.id for item in before.inputs} if before else set()
    for item in after.inputs:
        if item.id not in input_ids:
            changes.append(Change(ChangeKind.MEMBERSHIP_CHANGED, "inputs", _ABSENT, FieldValue(
                True, True, item.to_dict(),
            ), logical_input_id=item.id))
    for attr, kind, key in (
        ("requests", ChangeKind.REQUEST_ADDED, "key"), ("selections", ChangeKind.SELECTION_CHANGED, "name"),
        ("bindings", ChangeKind.BINDING_CHANGED, "id"), ("imports", ChangeKind.MEMBERSHIP_CHANGED, None),
    ):
        old = {getattr(item, key): item for item in getattr(before, attr)} if before and key else {}
        if key is None:
            old_values = [item.to_dict() for item in before.imports] if before else []
            new_values = [item.to_dict() for item in after.imports]
            if old_values != new_values:
                changes.append(Change(kind, attr, FieldValue(True, True, old_values), FieldValue(True, True, new_values)))
            continue
        for item in getattr(after, attr):
            previous = old.get(getattr(item, key))
            if item != previous:
                changes.append(Change(
                    kind, attr, _ABSENT if previous is None else FieldValue(True, True, previous.to_dict()),
                    FieldValue(True, True, item.to_dict()), request_key=item.key if attr == "requests" else None,
                ))
    return tuple(changes)


class SnapshotImporterService:
    """Read untrusted definitions and commit a selected copy through the transaction port."""

    def __init__(self, transaction: ProjectTransaction) -> None:
        self.transaction = transaction

    def load(self, reference: SnapshotReference, *, policy: ExecutionPolicy) -> ImportedDefinition:
        if reference.expected_id is not None:
            try:
                validate_digest(reference.expected_id, "snapshot")
            except ValidationError:
                raise _error(ErrorCode.INVALID_ARGUMENT, "Invalid expected Snapshot ID") from None
        try:
            if reference.origin is SnapshotOrigin.LOCAL:
                if reference.repository is not None or reference.revision is not None:
                    raise _error(ErrorCode.INVALID_ARGUMENT, "Local Snapshot references do not accept Git options")
                path = Path(reference.path).expanduser()
                if path.is_dir():
                    path /= "inputs.mona.json"
                descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
                with os.fdopen(descriptor, "rb") as stream:
                    if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                        raise _error(ErrorCode.INVALID_SNAPSHOT, "Snapshot path must identify a regular file")
                    snapshot = loads_snapshot(stream.read())
                commit = None
            elif reference.origin is SnapshotOrigin.GIT:
                if not reference.repository:
                    raise _error(ErrorCode.INVALID_ARGUMENT, "Git Snapshot references require a repository")
                path = relative_path(reference.path)
                commit, definitions = read_git_definitions(reference.repository, reference.revision, (path,), policy=policy)
                snapshot = loads_snapshot(definitions[path])
            else:
                raise _error(ErrorCode.INVALID_ARGUMENT, "Unsupported Snapshot reference kind")
        except ValidationError:
            raise _error(ErrorCode.INVALID_SNAPSHOT, "Snapshot definition failed format or identity validation") from None
        except FileNotFoundError:
            raise _error(ErrorCode.TARGET_NOT_FOUND, "Snapshot definition file was not found") from None
        except PermissionError:
            raise _error(ErrorCode.PERMISSION_DENIED, "Snapshot definition is not readable") from None
        except OSError:
            raise _error(ErrorCode.IO_ERROR, "Snapshot definition could not be read") from None
        if reference.expected_id is not None and snapshot.snapshot_id != reference.expected_id:
            raise _error(ErrorCode.IDENTITY_MISMATCH, "Snapshot differs from the expected identity")
        return ImportedDefinition(reference, snapshot, commit)

    def plan(
        self, request: ImportRequest, *, policy: ExecutionPolicy, placements: Mapping[str, str] | None = None,
    ) -> ImportPlan:
        source = self.load(request.source, policy=policy)
        try:
            _, proposed, changes = _build(request, source, {} if placements is None else placements)
            changes += _check_destinations(request.target, _new_destinations(request.target.snapshot, proposed))
        except OperationError as exc:
            return ImportPlan(request, source, None, (), (exc.diagnostic,))
        except ValidationError:
            diagnostic = Diagnostic(ErrorCode.IMPORT_CONFLICT, "Import scope or proposed definition is invalid")
            return ImportPlan(request, source, None, (), (diagnostic,))
        return ImportPlan(request, source, proposed, changes)

    def apply(self, plan: ImportPlan) -> ProjectView:
        if plan.definition is None or plan.diagnostics:
            diagnostic = plan.diagnostics[0] if plan.diagnostics else Diagnostic(ErrorCode.IMPORT_CONFLICT, "Import is blocked")
            raise OperationError(diagnostic)
        request, target = plan.request, plan.request.target
        if plan.source.reference != request.source or (
            request.source.expected_id is not None and request.source.expected_id != plan.source.snapshot.snapshot_id
        ):
            raise _error(ErrorCode.IMPORT_CONFLICT, "Import plan no longer matches the source reference")
        existing = {item.id for item in target.snapshot.inputs} if target.snapshot else set()
        wanted = select_input_ids(request.scope, plan.source.snapshot)
        overrides = {item.id: item.path for item in plan.definition.inputs if item.id in wanted and item.id not in existing}
        intent, definition, changes = _build(request, plan.source, overrides)
        definition_changes = tuple(change for change in plan.changes if change.field != _DESTINATION_FIELD)
        if definition != plan.definition or changes != definition_changes:
            raise _error(ErrorCode.IMPORT_CONFLICT, "Import plan differs from the proposed values")
        return self._commit(target, intent, definition)

    def apply_comparison(
        self, target: ProjectView, report: ThreeWayReport, *, base: ImportRecord | None,
        upstream: Snapshot, selected: Iterable[tuple[str, str]], scope: InputScope = ALL_INPUTS,
    ) -> ProjectView:
        """Apply explicitly chosen comparison rows atomically to a project definition."""
        intent = _validate_target(target)
        if target.snapshot is None:
            raise _error(ErrorCode.IMPORT_CONFLICT, "Three-way update requires a local Snapshot")
        local = target.snapshot
        proposed = ThreeWayDiffService().apply(
            report, base=base, local=local, upstream=upstream, selected=selected, scope=scope,
        )
        if proposed == local:
            return self._commit(target, intent, local)
        old_requests = {item.key for item in local.requests}
        resolutions = []
        for record in proposed.requests:
            if record.key not in old_requests:
                assert base is not None
                request = import_request_for_members(
                    base.snapshot_id, record.members, target_filename=target.files.snapshot, url=base.url, commit=base.commit,
                )
                intent = intent.with_request(request)
                record = replace(record, fingerprint=request.fingerprint)
            resolutions.append(record)
        intent = intent.without_bindings({item.id for item in local.bindings} - {item.id for item in proposed.bindings})
        intent = intent.without_selections({item.name for item in local.selections} - {item.name for item in proposed.selections})
        intent = _merge_intent_relationships(intent, local, proposed.selections, proposed.bindings)
        updated = replace(proposed, requests=tuple(resolutions), intent_fingerprint=intent.fingerprint)
        return self._commit(target, intent, updated)

    def _commit(self, target: ProjectView, intent: Intent, definition: Snapshot) -> ProjectView:
        if definition == target.snapshot:
            if self.transaction.revision(target.files) != target.revision:
                raise _error(ErrorCode.PROJECT_CHANGED, "Project definition changed after import planning")
            return target
        scopes = (WriteScope(target.files.root, (target.files.intent, target.files.snapshot), purpose=WritePurpose.PROJECT_METADATA),)
        with self.transaction.begin(target.files, expected=target.revision, write_scopes=scopes) as session:
            _check_destinations(target, _new_destinations(target.snapshot, definition))
            session.stage(ProjectMutation(intent=intent, snapshot=definition))
            revision = session.commit()
        return replace(target, revision=revision, intent=intent, snapshot=definition)
