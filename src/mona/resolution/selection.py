"""Selection edits and immutable projections of pinned inputs."""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import replace

from mona.contracts.common import InputScope, WritePurpose, WriteScope
from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError
from mona.contracts.resolution import ProjectView
from mona.contracts.storage import ProjectMutation, ProjectTransaction
from mona.core.canonical import ValidationError
from mona.core.intent import Intent, IntentSelection
from mona.core.models import LogicalInput
from mona.core.pending import PendingResolution
from mona.core.snapshot import Snapshot
from mona.resolution.pending import validate_pending
from mona.resolution.scope import (
    ALL_INPUTS,
    select_input_ids,
)


def _selection_error(message: str, code: ErrorCode = ErrorCode.INVALID_SELECTION) -> OperationError:
    return OperationError(Diagnostic(code, message))


def _references(values: Iterable[str]) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)):
        raise _selection_error("Selection members require a sequence of references.")
    try:
        return IntentSelection("members", tuple(values)).members
    except ValidationError:
        raise _selection_error("A Selection member reference is invalid or duplicated.") from None


def _definition(project: ProjectView) -> Snapshot | PendingResolution | None:
    return project.pending if project.pending is not None else project.snapshot


def _member_map(
    intent: Intent, definition: Snapshot | PendingResolution | None,
) -> dict[str, tuple[LogicalInput, ...]]:
    """Use only adopted request mappings that still match the editable request."""
    if definition is None:
        return {}
    fingerprints = {request.key: request.fingerprint for request in intent.requests}
    by_id = {item.id: item for item in definition.inputs}
    return {
        record.key: tuple(by_id[member] for member in record.members)
        for record in definition.requests if fingerprints.get(record.key) == record.fingerprint
    }


def _input_ids(intent: Intent, definition: Snapshot | PendingResolution | None) -> set[str]:
    if definition is None:
        return set()
    keys = {request.key for request in intent.requests}
    return {member for request in definition.requests if request.key in keys for member in request.members}


def _expand(
    reference: str, adopted: dict[str, tuple[LogicalInput, ...]], input_ids: set[str],
) -> tuple[str, ...] | None:
    if not reference.startswith("request:"):
        if reference not in input_ids:
            raise _selection_error("The Selection references an unknown Logical Input ID.")
        return (reference,)
    key, separator, member = reference[len("request:"):].partition("#")
    if key not in adopted:
        return None
    result = tuple(
        item.id for item in adopted[key]
        if not separator or any(source.member == member for source in item.sources)
    )
    if not result:
        raise _selection_error("The Selection references an unknown adopted request member.")
    return result


def _with_selection(intent: Intent, name: str, members: Iterable[str]) -> Intent:
    try:
        return intent.with_selection(IntentSelection(name, tuple(members)))
    except ValidationError:
        raise _selection_error("The Selection name or request reference is invalid.") from None


class SelectionManager:
    """Edit only named membership definitions under the project revision lock."""

    def __init__(self, transactions: ProjectTransaction, *, preview: bool = False) -> None:
        self._transactions = transactions
        self._preview = preview

    @staticmethod
    def _intent(project: ProjectView) -> Intent:
        if project.intent is None:
            raise _selection_error("The project does not contain an Intent.", ErrorCode.INVALID_INTENT)
        return project.intent

    def list(self, project: ProjectView) -> tuple[IntentSelection, ...]:
        return tuple(sorted(self._intent(project).selections, key=lambda selection: selection.name))

    def get(self, project: ProjectView, name: str) -> IntentSelection:
        for item in self._intent(project).selections:
            if item.name == name:
                return item
        raise _selection_error("The named Selection is not defined in Intent.")

    def members(self, project: ProjectView, name: str) -> tuple[str, ...]:
        selection = self.get(project, name)
        validate_pending(project)
        definition = _definition(project)
        intent = self._intent(project)
        adopted = _member_map(intent, definition)
        input_ids = _input_ids(intent, definition)
        members: set[str] = set()
        for reference in selection.members:
            expanded = _expand(reference, adopted, input_ids)
            if expanded is None:
                raise _selection_error(
                    "The Selection includes a request whose members have not been adopted.",
                    ErrorCode.RESOLUTION_INCOMPLETE,
                )
            members.update(expanded)
        return tuple(sorted(members))

    def create(self, project: ProjectView, name: str, members: Iterable[str] = ()) -> ProjectView:
        self._check_name_available(project, name)
        return self._write(project, _with_selection(self._intent(project), name, _references(members)))

    def replace_members(self, project: ProjectView, name: str, members: Iterable[str]) -> ProjectView:
        self.get(project, name)
        return self._write(project, _with_selection(self._intent(project), name, _references(members)))

    def add_members(self, project: ProjectView, name: str, members: Iterable[str]) -> ProjectView:
        current = self.get(project, name)
        references = dict.fromkeys((*current.members, *_references(members)))
        return self._write(project, _with_selection(self._intent(project), name, references))

    def remove_members(self, project: ProjectView, name: str, members: Iterable[str]) -> ProjectView:
        intent = self._intent(project)
        selection = self.get(project, name)
        requested = set(_references(members))
        if not requested:
            return self._write(project, intent)
        definition = _definition(project)
        adopted = _member_map(intent, definition)
        input_ids = _input_ids(intent, definition)
        removed, references = set(), set()
        for ref in selection.members:
            if ref in requested:
                removed.add(ref)
                continue
            if not ref.startswith("request:"):
                references.add(ref)
                continue
            expanded = set(_expand(ref, adopted, input_ids) or ())
            affected = requested & expanded
            if affected:
                removed.update(affected)
                references.update(expanded - affected)
            else:
                references.add(ref)
        if requested - removed:
            raise _selection_error("A requested removal is not a member of this Selection.")
        return self._write(project, _with_selection(intent, name, references))

    def rename(self, project: ProjectView, name: str, new_name: str) -> ProjectView:
        intent = self._intent(project)
        selection = self.get(project, name)
        if name == new_name:
            return self._write(project, intent)
        self._check_name_available(project, new_name)
        return self._write(project, _with_selection(
            intent.without_selections((name,)), new_name, selection.members,
        ))

    def delete(self, project: ProjectView, name: str) -> ProjectView:
        self.get(project, name)
        return self._write(project, self._intent(project).without_selections((name,)))

    def _check_name_available(self, project: ProjectView, name: str) -> None:
        if any(item.name == name for item in self.list(project)):
            raise _selection_error("The Selection name is already defined.")
        if project.pending is not None and any(item.name == name for item in project.pending.selections):
            raise _selection_error("The Selection name is already defined in Pending.")

    def _write(self, project: ProjectView, intent: Intent) -> ProjectView:
        pending = validate_pending(project)
        previous = self._intent(project)
        if intent == previous:
            return project
        definition = _definition(project)
        adopted = _member_map(intent, definition)
        input_ids = _input_ids(intent, definition)
        old_selections = {item.name: item for item in previous.selections}
        for selection in intent.selections:
            if selection != old_selections.get(selection.name):
                for reference in selection.members:
                    _expand(reference, adopted, input_ids)

        files = project.files
        paths = (files.intent,)
        if pending is not None:
            # Intent-defined Selections can change. Preserve any projected
            # selections carried by a definition imported from another project.
            try:
                selections, _ = intent.resolve_relationships(adopted)
                retained = tuple(item for item in pending.selections if item.name not in old_selections)
                pending = replace(
                    pending, intent_fingerprint=intent.fingerprint, selections=retained + selections,
                )
                intent = intent.with_pending(pending.pending_id, pending.record_id)
                validate_pending(replace(project, intent=intent, pending=pending))
            except ValidationError:
                raise _selection_error("The edited Selection cannot resolve against the adopted scope.") from None
            paths += (files.pending,)

        if self._preview:
            return replace(project, intent=intent, pending=pending)

        scope = WriteScope(files.root, paths, purpose=WritePurpose.PROJECT_METADATA)
        with self._transactions.begin(files, expected=project.revision, write_scopes=(scope,)) as session:
            session.stage(ProjectMutation(intent=intent, pending=pending))
            revision = session.commit()
        return replace(project, revision=revision, intent=intent, pending=pending)


def snapshot_for_inputs(
    definition: Snapshot | PendingResolution, selected: Collection[str],
) -> Snapshot:
    """Make a standalone Snapshot from a fully pinned, explicitly selected set."""
    if isinstance(selected, (str, bytes)):
        raise ValidationError("A Snapshot projection requires a collection of logical input IDs")
    ids = set(selected)
    original = {item.id for item in definition.inputs}
    if ids == original:
        if isinstance(definition, Snapshot):
            return definition
        if not definition.unpinned:
            return definition.promote()
    if not original.issuperset(ids):
        raise ValidationError("A Snapshot projection includes an unknown Logical Input ID")
    for item in definition.inputs:
        if item.id in ids and item.content is None:
            raise OperationError(Diagnostic(
                ErrorCode.UNPINNED_INPUT, "A selected input has no pinned Content.", logical_input_id=item.id,
            ))
    if isinstance(definition, Snapshot):
        # Use the same portable projection as Pending. It drops import
        # comparison fields which became invalid when relationships changed.
        definition = PendingResolution(
            definition.inputs,
            definition.requests,
            definition.intent_fingerprint,
            selections=definition.selections,
            bindings=definition.bindings,
            metadata=definition.metadata,
            imports=definition.imports,
        )
    if ids:
        return definition.partial_snapshot(ids)
    return Snapshot((), (), definition.intent_fingerprint, metadata=definition.metadata)


def select_snapshot(
    definition: Snapshot | PendingResolution, scope: InputScope = ALL_INPUTS,
) -> Snapshot:
    """Resolve one operation scope and save only the pinned relationships it includes."""
    return snapshot_for_inputs(definition, select_input_ids(scope, definition))
