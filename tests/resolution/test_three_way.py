from dataclasses import replace

import pytest

from mona.contracts.common import InputScope, Selector, SelectorKind
from mona.contracts.diagnostics import ErrorCode, OperationError
from mona.contracts.resolution import ThreeWayDiff, ThreeWayDisposition
from mona.core.binding import Binding, Child, project_bindings
from mona.core.canonical import digest
from mona.core.models import Content, LogicalInput, Selection, Source
from mona.core.snapshot import (
    ImportedInput,
    ImportRecord,
    RequestResolution,
    Snapshot,
    import_field_fingerprint,
)
from mona.resolution.three_way import ThreeWayDiffService, normalized_import_fields


def _source(value):
    return Source("url", url=f"https://data.example.org/{value}")


def _snapshot():
    inputs = (
        LogicalInput("a", "data/a", (_source("a"),), Content.from_bytes(b"a")),
        LogicalInput("b", "data/b", (_source("b"),), Content.from_bytes(b"b")),
    )
    return Snapshot(inputs, (RequestResolution("request", digest("request", 1), ("a", "b")),), digest("intent", 1))


def _base(original, *, missing=()):
    fields = normalized_import_fields(original, {item.id for item in original.inputs})
    return ImportRecord(original.snapshot_id, tuple(ImportedInput(key, key, {
        name: import_field_fingerprint(name, value) for name, value in values.items() if name not in missing
    }) for key, values in fields.items()))


def _edit(definition, *, input_id="a", **changes):
    return replace(definition, inputs=tuple(
        replace(item, **changes) if item.id == input_id else item for item in definition.inputs
    ))


def _remove(definition, input_id="a"):
    ids = {item.id for item in definition.inputs} - {input_id}
    imports = []
    for record in definition.imports:
        members = tuple(member for member in record.members if member.target_input_id != input_id)
        if members:
            imports.append(replace(record, members=members))
    return replace(
        definition, inputs=tuple(item for item in definition.inputs if item.id in ids),
        requests=tuple(replace(item, members=tuple(set(item.members) & ids)) for item in definition.requests),
        selections=tuple(replace(item, members=tuple(set(item.members) & ids)) for item in definition.selections),
        bindings=project_bindings(definition.bindings, definition.inputs, ids), imports=tuple(imports),
    )


def _change(report, field, input_id="a"):
    return next(change for change in report.changes if change.target_input_id == input_id and change.field == field)


@pytest.mark.parametrize(("left", "right", "expected"), [
    (None, None, ThreeWayDisposition.UNCHANGED),
    (None, "upstream", ThreeWayDisposition.UPSTREAM_ONLY),
    ("local", None, ThreeWayDisposition.LOCAL_ONLY),
    ("shared", "shared", ThreeWayDisposition.BOTH_SAME),
    ("local", "upstream", ThreeWayDisposition.CONFLICT),
])
def test_at_29_three_way_classifies_each_value_change(left, right, expected):
    origin = _snapshot()
    base = _base(origin)
    local = _edit(origin, path=left) if left else origin
    upstream = _edit(origin, path=right) if right else origin
    service = ThreeWayDiffService()
    assert isinstance(service, ThreeWayDiff)
    report = service.compare(base, local, upstream)
    assert _change(report, "path").disposition is expected
    assert _change(report, "content").disposition is ThreeWayDisposition.UNCHANGED
    assert service.apply(report, base=base, local=local, upstream=upstream, selected=()) is local


def test_at_29_upstream_deleted_local_excluded_deletion_conflict_and_missing_base():
    origin = _snapshot()
    base = _base(origin)
    deleted = _remove(origin)
    changed = _edit(origin, sources=(_source("changed"),))
    service = ThreeWayDiffService()
    for local, upstream, disposition in (
        (origin, deleted, ThreeWayDisposition.UPSTREAM_DELETED),
        (deleted, origin, ThreeWayDisposition.LOCAL_EXCLUDED),
        (changed, deleted, ThreeWayDisposition.CONFLICT),
        (deleted, changed, ThreeWayDisposition.CONFLICT),
        (deleted, deleted, ThreeWayDisposition.BOTH_SAME),
    ):
        result = service.compare(base, local, upstream)
        row = _change(result, "membership")
        assert row.disposition is disposition
        assert row.local.present == (local is not deleted)
        assert row.upstream.present == (upstream is not deleted)
    for incomplete in (None, _base(origin, missing=("sources",))):
        report = service.compare(incomplete, origin, deleted)
        assert report.diagnostics[0].code is ErrorCode.IMPORT_BASE_MISSING
        assert _change(report, "membership").disposition is ThreeWayDisposition.BASE_MISSING
        assert _change(report, "sources").disposition is ThreeWayDisposition.BASE_MISSING
        with pytest.raises(OperationError, match="reliable comparison base"):
            service.apply(report, base=incomplete, local=origin, upstream=deleted, selected=(("a", "membership"),))


def test_explicit_apply_preserves_local_content_and_unselected_fields_and_rejects_stale_report():
    origin = _snapshot()
    base = _base(origin)
    local = _edit(replace(origin, imports=(base,)), path="local/a", content=Content.from_bytes(b"changed local"))
    upstream = _edit(origin, path="external/a", sources=(_source("new"),))
    upstream = replace(upstream, selections=(Selection("chosen", ("a",)),))
    service = ThreeWayDiffService()
    report = service.compare(base, local, upstream)
    assert _change(report, "path").disposition is ThreeWayDisposition.CONFLICT
    result = service.apply(report, base=base, local=local, upstream=upstream, selected=(("a", "path"), ("a", "sources")))
    assert result.inputs[0].path == "external/a"
    assert result.inputs[0].sources == (_source("new"),)
    assert result.inputs[0].content == local.inputs[0].content
    assert result.selections == local.selections
    assert result.imports == (base,)
    with pytest.raises(OperationError, match="no longer matches"):
        service.apply(report, base=base, local=result, upstream=upstream, selected=(("a", "path"),))


def test_binding_application_requires_selecting_changes_for_each_affected_input():
    group = Binding("group", "OrderedGroup", (Child("member", "a"), Child("member", "b")))
    origin = replace(_snapshot(), bindings=(group,))
    base = _base(origin)
    local = replace(origin, imports=(base,))
    upstream = replace(origin, bindings=(replace(group, children=group.children[::-1]),))
    service = ThreeWayDiffService()
    report = service.compare(base, local, upstream)
    assert [_change(report, "bindings", value).disposition for value in ("a", "b")] == [ThreeWayDisposition.UPSTREAM_ONLY] * 2
    with pytest.raises(OperationError, match="every affected"):
        service.apply(report, base=base, local=local, upstream=upstream, selected=(("a", "bindings"),))
    result = service.apply(report, base=base, local=local, upstream=upstream, selected=(("a", "bindings"), ("b", "bindings")))
    assert result.bindings == upstream.bindings


def test_explicit_deletion_projects_choices_and_keeps_other_fixed_values():
    snapshot = _snapshot()
    base = _base(snapshot)
    local = replace(snapshot, imports=(base,))
    upstream = _remove(snapshot)
    service = ThreeWayDiffService()
    report = service.compare(base, local, upstream)
    result = service.apply(report, base=base, local=local, upstream=upstream, selected=(("a", "membership"),))
    assert result.inputs == (local.inputs[1],)
    assert tuple(member.target_input_id for member in result.imports[0].members) == ("b",)
    assert result.requests[0].members == ("b",)



def test_scoped_deletion_cannot_change_a_binding_on_an_out_of_scope_input():
    pair = Binding("pair", "Pair", (Child("R1", "a"), Child("R2", "b")))
    origin = replace(_snapshot(), bindings=(pair,))
    base = _base(origin)
    local = replace(origin, imports=(base,))
    upstream = _remove(origin)
    service = ThreeWayDiffService()
    report = service.compare(base, local, upstream)
    scope = InputScope(False, (Selector(SelectorKind.PATH, "data/a"),))
    with pytest.raises(OperationError, match="Binding outside the comparison scope"):
        service.apply(report, base=base, local=local, upstream=upstream,
                      selected=(("a", "membership"),), scope=scope)
    expanded = InputScope(False, (Selector(SelectorKind.PATH, "data/a"), Selector(SelectorKind.PATH, "data/b")))
    result = service.apply(report, base=base, local=local, upstream=upstream,
                           selected=(("a", "membership"),), scope=expanded)
    assert result.bindings[0].kind == "PartialPair"


def test_three_way_scope_translates_side_specific_ids_before_exclusion():
    origin = _snapshot()
    renamed = replace(origin.inputs[0], id="local-a", path="copied/a")
    original_base = _base(origin)
    base = replace(original_base, members=tuple(
        replace(row, target_input_id=renamed.id) if row.source_input_id == "a" else row
        for row in original_base.members
    ))
    local = replace(origin, inputs=(renamed, origin.inputs[1]), imports=(base,),
                    requests=(origin.requests[0].with_members((renamed.id, "b")),))
    service = ThreeWayDiffService()
    report = service.compare(base, local, origin)
    include = Selector(SelectorKind.PATH, "copied/a")
    exclude = Selector(SelectorKind.PATH, "data/a")
    rows = service.scoped_rows(report, local, origin, InputScope(False, (include,)))
    assert {(row.source_input_id, row.target_input_id) for row in rows} == {("a", renamed.id)}
    assert not service.scoped_rows(report, local, origin, InputScope(False, (include,), (exclude,)))
