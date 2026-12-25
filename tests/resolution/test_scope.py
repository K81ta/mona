from __future__ import annotations

import pytest

from mona.contracts.common import InputScope, InputSet, Selector, SelectorKind
from mona.contracts.diagnostics import ErrorCode
from mona.core.binding import Binding, Child
from mona.core.canonical import ValidationError
from mona.core.models import LogicalInput, Selection, Source
from mona.resolution.scope import ScopeError, project_input_set, select_input_ids


def _leaf(id_, source, role="file"):
    return LogicalInput(id_, f"data/{id_}", (source,), role=role)


def _definition():
    source = Source("ena", "ERR17", "ena_fastq", "read.fastq", metadata={"archive_sample": "ERS17"})
    local = Source("local")
    return InputSet(
        (_leaf("left", source), _leaf("right", source), _leaf("ref", local), _leaf("anno", local)),
        (Selection("overlap", ("left", "anno")), Selection("empty", ())),
        (
            Binding("pair", "Pair", (Child("R1", "left"), Child("R2", "right"))),
            Binding("run", "Run", (Child("pair", "pair"),)),
            Binding("sample", "Sample", (Child("run", "run"),), sample_key="cow A"),
            Binding("assembly", "ReferenceSet", (Child("genome", "ref"), Child("annotation", "anno"))),
        ),
    )


def test_include_union_minus_exclude_projects_both_partial_binding_kinds():
    definition = _definition()
    scope = InputScope(
        False,
        (Selector(SelectorKind.SAMPLE, "cow A"), Selector(SelectorKind.REFERENCE_SET, "assembly")),
        (Selector(SelectorKind.LOGICAL_INPUT, "right"), Selector(SelectorKind.LOGICAL_INPUT, "ref")),
    )
    selected = select_input_ids(scope, definition)
    assert selected == {"left", "anno"}
    reduced = project_input_set(definition, selected)
    assert {item.id for item in reduced.inputs} == selected
    assert reduced.selections == (Selection("overlap", ("left", "anno")),)
    bindings = {item.id: item for item in reduced.bindings}
    assert bindings["pair"].kind == "PartialPair"
    assert bindings["pair"].children == (Child("R1", "left"),)
    assert bindings["assembly"].kind == "PartialReferenceSet"
    assert bindings["assembly"].children == (Child("annotation", "anno"),)


@pytest.mark.parametrize(("kind", "name"), [
    (SelectorKind.SAMPLE, "ERS17"), (SelectorKind.SAMPLE, "sample"),
    (SelectorKind.RUN, "run"), (SelectorKind.RUN, "ERR17"),
])
def test_scopes_resolve_explicit_binding_and_archive_identifiers(kind, name):
    definition = _definition()
    assert select_input_ids(InputScope(False, (Selector(kind, name),)), definition) == {"left", "right"}


def test_scope_checks_both_sides_and_accepts_explicit_empty_selection():
    definition = _definition()
    other = InputSet((_leaf("extra", Source("local")),), (Selection("overlap", ("extra",)),))
    scope = InputScope(
        False, (Selector(SelectorKind.SELECTION, "overlap"),), (Selector(SelectorKind.LOGICAL_INPUT, "extra"),),
    )
    assert select_input_ids(scope, definition, other) == {"left", "anno"}
    assert select_input_ids(InputScope(False, (Selector(SelectorKind.SELECTION, "empty"),)), definition) == set()
    assert project_input_set(definition, select_input_ids(InputScope(), definition)) == definition


def test_missing_explicit_selection_and_exclusion_fail():
    definition = _definition()
    with pytest.raises(ScopeError) as missing:
        select_input_ids(InputScope(False, (Selector(SelectorKind.SELECTION, "unknown"),)), definition)
    assert missing.value.diagnostic.code is ErrorCode.INVALID_SELECTION
    with pytest.raises(ScopeError) as exclusion:
        select_input_ids(InputScope(exclude=(Selector(SelectorKind.RUN, "unknown"),)), definition)
    assert exclusion.value.diagnostic.code is ErrorCode.TARGET_NOT_FOUND
    with pytest.raises(ValidationError, match="unknown logical input"):
        project_input_set(definition, {"extra"})
