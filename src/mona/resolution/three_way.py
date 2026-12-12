"""Scoped comparison of imported definitions and explicit application of changes."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import replace

from mona.contracts.common import InputScope
from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError, Severity
from mona.contracts.resolution import (
    FieldValue,
    ThreeWayChange,
    ThreeWayReport,
)
from mona.contracts.resolution import ThreeWayDisposition as Disposition
from mona.core.binding import Binding, Child, compile_forest, project_bindings
from mona.core.canonical import JSONValue, ValidationError, digest
from mona.core.intent import Request
from mona.core.models import Content, LogicalInput, Selection, Source
from mona.core.snapshot import (
    IMPORT_FIELDS,
    ImportedInput,
    ImportRecord,
    RequestLayout,
    RequestResolution,
    Snapshot,
    import_field_fingerprint,
)

from .scope import ALL_INPUTS, select_input_ids

_ABSENT = FieldValue(True, False)


def _present(value: JSONValue = None) -> FieldValue:
    return FieldValue(True, True, value)


def _invalid(message: str) -> OperationError:
    return OperationError(Diagnostic(ErrorCode.IMPORT_CONFLICT, message))


def _binding_lineage(
    inputs: tuple[LogicalInput, ...], bindings: tuple[Binding, ...],
) -> dict[str, list[JSONValue]]:
    parents = {
        child.ref: (binding, child.role, index)
        for binding in bindings for index, child in enumerate(binding.children)
    }
    lineages = {}
    for item in inputs:
        current = item.id
        lineage = []
        while current in parents:
            binding, role, position = parents[current]
            node = {"id": binding.id, "kind": binding.kind, "child_role": role}
            if binding.sample_key is not None:
                node["sample_key"] = binding.sample_key
            if binding.label is not None:
                node["label"] = binding.label
            if binding.ordered:
                node["position"] = position
            lineage.append(node)
            current = binding.id
        lineages[item.id] = lineage
    return lineages


def normalized_import_fields(snapshot: Snapshot, ids: set[str]) -> dict[str, dict[str, JSONValue]]:
    """Normalize each occurrence independently, with bindings projected to the imported scope."""
    inputs = tuple(item for item in snapshot.inputs if item.id in ids)
    bound = _binding_lineage(inputs, project_bindings(snapshot.bindings, snapshot.inputs, {i.id for i in inputs}))
    selections = defaultdict(list)
    for selection in snapshot.selections:
        for member in selection.members:
            if member in ids:
                selections[member].append(selection.name)
    return {
        item.id: {
            "content": item.content.to_dict(),
            "sources": [source.to_dict() for source in item.sources],
            "path": item.path,
            "role": item.role,
            "selections": selections[item.id],
            "bindings": bound[item.id],
        }
        for item in inputs
    }


def _disposition(
    name: str, fingerprint: str | None, local: FieldValue, upstream: FieldValue,
) -> Disposition:
    if fingerprint is None:
        return Disposition.BASE_MISSING
    if not local.present and not upstream.present:
        return Disposition.BOTH_SAME
    local_changed = not local.present or import_field_fingerprint(name, local.value) != fingerprint
    upstream_changed = not upstream.present or import_field_fingerprint(name, upstream.value) != fingerprint
    if not upstream.present:
        return Disposition.CONFLICT if local_changed else Disposition.UPSTREAM_DELETED
    if not local.present:
        return Disposition.CONFLICT if upstream_changed else Disposition.LOCAL_EXCLUDED
    if local_changed and upstream_changed:
        return Disposition.BOTH_SAME if local == upstream else Disposition.CONFLICT
    if upstream_changed:
        return Disposition.UPSTREAM_ONLY
    if local_changed:
        return Disposition.LOCAL_ONLY
    return Disposition.UNCHANGED


def _membership_disposition(
    base: ImportRecord | None, local: bool, upstream: bool, fields: tuple[ThreeWayChange, ...],
) -> Disposition:
    if base is None:
        return Disposition.BASE_MISSING
    if local == upstream:
        return Disposition.UNCHANGED if local else Disposition.BOTH_SAME
    cases = {field.disposition for field in fields}
    if Disposition.CONFLICT in cases:
        return Disposition.CONFLICT
    if Disposition.BASE_MISSING in cases:
        return Disposition.BASE_MISSING
    return Disposition.UPSTREAM_DELETED if local else Disposition.LOCAL_EXCLUDED


def import_request_for_members(
    snapshot_id: str, member_ids: Iterable[str], *, target_filename: str = "inputs.mona.json",
    url: str | None = None, commit: str | None = None, path: str | None = None,
) -> Request:
    key = "import-" + digest("import-request", [snapshot_id, sorted(member_ids)]).rsplit(":", 1)[-1]
    if url is not None:
        return Request(key, "snapshot", url=url, git_ref=commit, git_path=path, snapshot_id=snapshot_id)
    return Request(key, "snapshot", path=target_filename, snapshot_id=snapshot_id)


class ThreeWayDiffService:
    """Compare using persisted field fingerprints and apply chosen upstream values."""

    def compare(self, base: ImportRecord | None, local: Snapshot, upstream: Snapshot) -> ThreeWayReport:
        if base is None:
            ids = sorted({item.id for item in local.inputs} | {item.id for item in upstream.inputs})
            members = tuple(ImportedInput(value, value) for value in ids)
        else:
            members = base.members
        local_fields = normalized_import_fields(local, {member.target_input_id for member in members})
        upstream_fields = normalized_import_fields(upstream, {member.source_input_id for member in members})
        changes = []
        missing = base is None
        for member in members:
            left = local_fields.get(member.target_input_id)
            right = upstream_fields.get(member.source_input_id)
            fields = []
            for name in sorted(IMPORT_FIELDS):
                lval = _present(left[name]) if left is not None else _ABSENT
                rval = _present(right[name]) if right is not None else _ABSENT
                fingerprint = member.fingerprints.get(name)
                disposition = _disposition(name, fingerprint, lval, rval)
                fields.append(ThreeWayChange(
                    member.source_input_id, member.target_input_id, name, disposition, fingerprint, lval, rval,
                ))
            membership = _membership_disposition(base, left is not None, right is not None, tuple(fields))
            changes.append(ThreeWayChange(
                member.source_input_id, member.target_input_id, "membership", membership, None,
                _present(True) if left is not None else _ABSENT, _present(True) if right is not None else _ABSENT,
            ))
            changes.extend(fields)
            missing |= any(field.disposition is Disposition.BASE_MISSING for field in fields)
        diagnostics = () if not missing else (Diagnostic(
            ErrorCode.IMPORT_BASE_MISSING, "One or more imported fields lack a comparison base", Severity.WARNING,
        ),)
        return ThreeWayReport(
            base.snapshot_id if base is not None else None,
            upstream.snapshot_id, local.snapshot_id, tuple(changes), diagnostics,
        )

    @staticmethod
    def scoped_rows(
        report: ThreeWayReport, local: Snapshot, upstream: Snapshot, scope: InputScope,
    ) -> tuple[ThreeWayChange, ...]:
        """Resolve selectors on either side and filter by corresponding import occurrence."""
        if scope == ALL_INPUTS:
            return report.changes
        local_ids = {}
        upstream_ids = defaultdict(set)
        for row in report.changes:
            local_ids[row.target_input_id] = (row.target_input_id,)
            upstream_ids[row.source_input_id].add(row.target_input_id)
        selected = select_input_ids(scope, local, upstream, member_maps=(local_ids, upstream_ids))
        return tuple(row for row in report.changes if row.target_input_id in selected)

    def apply(
        self, report: ThreeWayReport, *, base: ImportRecord | None, local: Snapshot, upstream: Snapshot,
        selected: Iterable[tuple[str, str]], scope: InputScope = ALL_INPUTS,
    ) -> Snapshot:
        """Return a new Snapshot after choosing explicit (target input ID, field) pairs."""
        if report != self.compare(base, local, upstream):
            raise _invalid("The three-way comparison no longer matches the supplied definitions")
        keys = tuple(selected)
        if len(keys) != len(set(keys)):
            raise _invalid("A three-way change was selected more than once")
        if not keys:
            return local
        rows = self.scoped_rows(report, local, upstream, scope)
        changes = {(item.target_input_id, item.field): item for item in rows}
        choices = defaultdict(dict)
        for key in keys:
            change = changes.get(key)
            if change is None or change.disposition is Disposition.BASE_MISSING:
                raise _invalid("A selected three-way change has no reliable comparison base")
            if change.local != change.upstream:
                choices[change.target_input_id][change.field] = change
        if not choices:
            return local
        try:
            result = _apply_choices(local, upstream, base, choices)
        except ValidationError:
            raise _invalid("Chosen upstream changes conflict with the remaining local definition") from None
        if scope != ALL_INPUTS:
            selected_ids = {row.target_input_id for row in rows}
            outside = tuple(item for item in local.inputs if item.id not in selected_ids)
            if _binding_lineage(outside, local.bindings) != _binding_lineage(outside, result.bindings):
                raise _invalid("These choices change a Binding outside the comparison scope")
        return result


def _apply_choices(
    local: Snapshot, upstream: Snapshot, base: ImportRecord | None,
    choices: Mapping[str, dict[str, ThreeWayChange]],
) -> Snapshot:
    assert base is not None
    items = {item.id: item for item in local.inputs}
    upstream_items = {item.id: item for item in upstream.inputs}
    selections = {item.name: set(item.members) for item in local.selections}
    removed = set()
    restored = set()
    bindings_changed = set()
    for target, fields in choices.items():
        membership = fields.get("membership")
        if membership is not None and not membership.upstream.present:
            if len(fields) != 1:
                raise _invalid("Input deletion cannot be combined with changes to its other fields")
            del items[target]
            removed.add(target)
            continue
        if membership is not None:
            if len(fields) != 1:
                raise _invalid("Restoring a locally excluded input already copies its upstream fields")
            items[target] = replace(upstream_items[membership.source_input_id], id=target)
            for selection in upstream.selections:
                if membership.source_input_id in selection.members:
                    selections.setdefault(selection.name, set()).add(target)
            restored.add(target)
            bindings_changed.add(target)
            continue
        attributes = {}
        for name, change in fields.items():
            if not change.local.present or not change.upstream.present:
                raise _invalid("Choose the membership change for a deleted or locally excluded input")
            value = change.upstream.value
            if name == "content":
                attributes[name] = Content.from_dict(value)
            elif name == "sources":
                attributes[name] = tuple(Source.from_dict(source) for source in value)
            elif name == "selections":
                for members in selections.values():
                    members.discard(target)
                for selection in value:
                    selections.setdefault(selection, set()).add(target)
            elif name == "bindings":
                bindings_changed.add(target)
            else:
                attributes[name] = value
        items[target] = replace(items[target], **attributes)

    bindings = project_bindings(local.bindings, local.inputs, {item.id for item in local.inputs} - removed)
    if bindings_changed:
        bindings = _apply_bindings(local, upstream, base, items, bindings, bindings_changed)

    requests = tuple(item.with_members(tuple(set(item.members) - removed)) for item in local.requests)
    imports = []
    for record in local.imports:
        members = tuple(member for member in record.members if member.target_input_id not in removed)
        if members:
            imports.append(replace(record, members=members))
    if restored:
        request = import_request_for_members(base.snapshot_id, restored, url=base.url, commit=base.commit)
        restored_paths = {item_id: items[item_id].path for item_id in restored}
        if request.key in {item.key for item in requests}:
            revised = []
            for record in requests:
                if record.key == request.key:
                    layout = record.layout
                    if layout is not None:
                        layout = replace(layout, paths={**layout.paths, **restored_paths})
                    record = replace(record, members=tuple(set(record.members) | restored), layout=layout)
                revised.append(record)
            requests = tuple(revised)
        else:
            requests += (RequestResolution(request.key, request.fingerprint, tuple(restored),
                                           RequestLayout(restored_paths)),)
        imports.append(replace(base, members=tuple(m for m in base.members if m.target_input_id in restored)))
    return Snapshot(
        tuple(items.values()), requests, local.intent_fingerprint,
        tuple(Selection(name, tuple(members - removed)) for name, members in selections.items()),
        bindings, local.metadata, tuple(imports),
    )


def _connected_bindings(bindings: tuple[Binding, ...], ids: set[str]) -> set[str]:
    parent_by_ref = {child.ref: binding.id for binding in bindings for child in binding.children}
    by_id = {binding.id: binding for binding in bindings}
    roots = set()
    for leaf in ids:
        current = leaf
        while current in parent_by_ref:
            current = parent_by_ref[current]
        if current in by_id:
            roots.add(current)
    connected = set()
    while roots:
        current = roots.pop()
        connected.add(current)
        roots.update(child.ref for child in by_id[current].children if child.ref in by_id)
    return connected


def _apply_bindings(
    local: Snapshot, upstream: Snapshot, base: ImportRecord, items: Mapping[str, LogicalInput],
    current: tuple[Binding, ...], selected: set[str],
) -> tuple[Binding, ...]:
    aliases = {m.source_input_id: m.target_input_id for m in base.members if m.target_input_id in items}
    if len(aliases) != sum(m.target_input_id in items for m in base.members):
        raise _invalid("Binding updates require a unique mapping of imported input occurrences")
    upstream_ids = {item.id for item in upstream.inputs} & aliases.keys()
    projected = project_bindings(upstream.bindings, upstream.inputs, upstream_ids)
    chosen_upstream = _connected_bindings(projected, {src for src, dst in aliases.items() if dst in selected})
    replaced = _connected_bindings(current, selected)
    replacements = tuple(
        replace(binding, children=tuple(Child(child.role, aliases.get(child.ref, child.ref)) for child in binding.children))
        for binding in projected if binding.id in chosen_upstream
    )
    result = tuple(binding for binding in current if binding.id not in replaced) + replacements
    compile_forest(result, items.values())
    surviving = tuple(item for item in local.inputs if item.id in items)
    before = _binding_lineage(surviving, current)
    after = _binding_lineage(surviving, result)
    if any(before[item.id] != after[item.id] for item in surviving if item.id not in selected):
        raise _invalid("Choose the binding changes for every affected local input")
    return result
