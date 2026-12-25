"""Resolve explicit operation scopes against adopted input definitions."""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import replace

from mona.contracts.common import InputScope, InputSet, Selector, SelectorKind
from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError
from mona.core.binding import Binding, project_bindings
from mona.core.canonical import ValidationError
from mona.core.pending import PendingResolution
from mona.core.snapshot import RequestResolution, Snapshot
from mona.core.state import WorkspaceEntry, WorkspaceState

Definition = InputSet | Snapshot | PendingResolution
ALL_INPUTS = InputScope()
_RUN_ACCESSION = re.compile(r"[SED]RR[0-9]+")
_SAMPLE_ACCESSION = re.compile(r"(?:GSM|[SED]RS|SAM(?:N|EA|D))[0-9]+")


class ScopeError(OperationError, ValidationError):
    """An explicit include or exclude did not resolve in any supplied definition."""


def _bind_selectors(binding: Binding) -> Iterable[Selector]:
    if binding.kind == "Run":
        yield Selector(SelectorKind.RUN, binding.id)
    elif binding.kind == "Sample":
        yield Selector(SelectorKind.SAMPLE, binding.id)
        if binding.sample_key is not None:
            yield Selector(SelectorKind.SAMPLE, binding.sample_key)
    elif binding.kind in {"ReferenceSet", "PartialReferenceSet"}:
        yield Selector(SelectorKind.REFERENCE_SET, binding.id)


def _matching_inputs(
    definition: Definition, selectors: frozenset[Selector],
) -> dict[Selector, set[str]]:
    outputs: dict[Selector, set[str]] = {}

    def add(kind: SelectorKind, value: str | None, members: Iterable[str]) -> None:
        if value is not None:
            selector = Selector(kind, value)
            if selector in selectors:
                outputs.setdefault(selector, set()).update(members)

    for selection in definition.selections:
        add(SelectorKind.SELECTION, selection.name, selection.members)
    for request in getattr(definition, "requests", ()):
        add(SelectorKind.REQUEST, request.key, request.members)
        add(SelectorKind.INPUT, request.key, request.members)

    needs_runs = any(selector.kind is SelectorKind.RUN for selector in selectors)
    needs_samples = any(selector.kind is SelectorKind.SAMPLE for selector in selectors)
    for item in definition.inputs:
        members = (item.id,)
        add(SelectorKind.LOGICAL_INPUT, item.id, members)
        add(SelectorKind.INPUT, item.id, members)
        add(SelectorKind.INPUT, item.path, members)
        add(SelectorKind.PATH, item.path, members)
        if not (needs_runs or needs_samples):
            continue
        for source in item.sources:
            if needs_runs:
                add(SelectorKind.RUN, source.metadata.get("run"), members)
                if source.accession is not None and _RUN_ACCESSION.fullmatch(source.accession):
                    add(SelectorKind.RUN, source.accession, members)
            if needs_samples:
                for sample in source.geo_samples:
                    add(SelectorKind.SAMPLE, sample, members)
                for field in ("archive_sample", "biosample", "geo_sample"):
                    add(SelectorKind.SAMPLE, source.metadata.get(field), members)
                if source.accession is not None and _SAMPLE_ACCESSION.fullmatch(source.accession):
                    add(SelectorKind.SAMPLE, source.accession, members)

    by_id = {binding.id: binding for binding in definition.bindings}
    for binding in definition.bindings:
        bound = [selector for selector in _bind_selectors(binding) if selector in selectors]
        if not bound:
            continue
        stack = [binding.id]
        members: set[str] = set()
        while stack:
            ref = stack.pop()
            node = by_id.get(ref)
            if node is None:
                members.add(ref)
            else:
                stack.extend(child.ref for child in node.children)
        for selector in bound:
            outputs.setdefault(selector, set()).update(members)
    return outputs


def select_input_ids(
    scope: InputScope, *definitions: Definition, declared_requests: Collection[str] = (),
    member_maps: tuple[Mapping[str, Collection[str]], ...] | None = None,
) -> frozenset[str]:
    """Return includes minus excludes, resolving explicit selectors across all sides.

    Empty named Selections resolve successfully. When comparing two definitions,
    a selector may exist on only one side, or match different IDs on each side.
    Optional maps translate each side's members into shared occurrence IDs before
    evaluating includes and excludes. A matched selector with no mapped members
    still resolves successfully.
    """
    if member_maps is not None and len(member_maps) != len(definitions):
        raise ValidationError("Each scoped definition requires a member map")

    def translated(index: int, ids: Iterable[str]) -> Iterable[str]:
        if member_maps is None:
            return ids
        return (target for item_id in ids for target in member_maps[index].get(item_id, ()))

    selectors = frozenset((*scope.include, *scope.exclude))
    matches: dict[Selector, set[str]] = {}
    if selectors:
        for index, definition in enumerate(definitions):
            for selector, members in _matching_inputs(definition, selectors).items():
                matches.setdefault(selector, set()).update(translated(index, members))
    for selector in selectors:
        if selector.kind in {SelectorKind.REQUEST, SelectorKind.INPUT} and selector.value in declared_requests:
            matches.setdefault(selector, set())
    for selector in (*scope.include, *scope.exclude):
        if selector not in matches:
            is_selection = selector.kind is SelectorKind.SELECTION
            message = f"The explicit {selector.kind.value} selector did not resolve."
            raise ScopeError(Diagnostic(
                ErrorCode.INVALID_SELECTION if is_selection else ErrorCode.TARGET_NOT_FOUND, message,
            ))
    selected = (
        {item_id for index, definition in enumerate(definitions)
         for item_id in translated(index, (item.id for item in definition.inputs))}
        if scope.all_inputs else
        {member for selector in scope.include for member in matches[selector]}
    )
    return frozenset(selected.difference(member for selector in scope.exclude for member in matches[selector]))


def project_input_set(definition: Definition, selected: Collection[str]) -> InputSet:
    """Project adopted inputs, Selections and the whole Binding forest together."""
    if isinstance(selected, (str, bytes)):
        raise ValidationError("A projection requires a collection of logical input IDs")
    ids = set(selected)
    original = {item.id for item in definition.inputs}
    if not original.issuperset(ids):
        raise ValidationError("A projection contains an unknown logical input")
    if ids == original:
        return InputSet(definition.inputs, definition.selections, definition.bindings)
    selections = []
    for selection in definition.selections:
        members = tuple(member for member in selection.members if member in ids)
        if members:
            selections.append(replace(selection, members=members))
    return InputSet(
        tuple(item for item in definition.inputs if item.id in ids),
        tuple(selections),
        project_bindings(definition.bindings, definition.inputs, ids),
    )


def project_requests(
    requests: Iterable[RequestResolution], selected: Collection[str], *, drop_empty: bool = True,
) -> tuple[RequestResolution, ...]:
    """Restrict adopted request memberships and optionally retain empty definitions."""
    ids = set(selected)
    result = []
    for record in requests:
        members = tuple(member for member in record.members if member in ids)
        if members or not drop_empty:
            result.append(record.with_members(members))
    return tuple(result)



def workspace_observations(
    snapshot_id: str | None, state: WorkspaceState | None,
) -> tuple[dict[str, WorkspaceEntry], bool, bool]:
    """Index the observations and distinguish their presence from pin provenance."""
    if state is None:
        return {}, False, False
    return {entry.input_id: entry for entry in state.entries}, True, state.snapshot_id == snapshot_id
