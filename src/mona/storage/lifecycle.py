"""Explicit changes to portable definitions, independent of local placement."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import replace

import tomlkit
from tomlkit.items import AoT, Comment

from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError
from mona.core.canonical import ValidationError
from mona.core.intent import Intent, dumps_intent, loads_intent
from mona.core.models import Content, Source
from mona.core.snapshot import Snapshot


def remove_requests(intent: Intent, keys: Iterable[str]) -> Intent:
    """Remove requests from the editable Intent, preserving its TOML document."""
    wanted = set(keys)
    updated = intent.without_requests(wanted)
    return _preserve_standalone_comments(intent, updated, "requests", wanted, "key")


def delete_selections(intent: Intent, names: Iterable[str]) -> Intent:
    wanted = set(names)
    updated = intent.without_selections(wanted)
    return _preserve_standalone_comments(intent, updated, "selections", wanted, "name")


def _preserve_standalone_comments(
    original: Intent, revised: Intent, collection: str, removed: set[str], identity: str,
) -> Intent:
    # TOML has no comment ownership. The parser stores comments preceding an
    # array-of-tables header in the preceding table's body.
    tables = tomlkit.parse(dumps_intent(original)).get(collection)
    if not isinstance(tables, AoT):
        return revised
    comments = tuple(
        item.as_string() for table in tables if table[identity] in removed
        for key, item in table.value.body if key is None and isinstance(item, Comment)
    )
    if not comments:
        return revised
    return loads_intent(dumps_intent(revised).rstrip() + "\n\n" + "".join(comments))


def exclude_members(intent: Intent, exclusions: Mapping[str, Iterable[str]]) -> Intent:
    """Remove named references from each specified Selection."""
    selections = {selection.name: selection for selection in intent.selections}
    changes = []
    for name, refs in exclusions.items():
        selection = selections.get(name)
        excluded = set(refs)
        if selection is None or not excluded <= set(selection.members):
            raise OperationError(Diagnostic(ErrorCode.TARGET_NOT_FOUND, "A Selection or member was not found"))
        changes.append(replace(selection, members=tuple(ref for ref in selection.members if ref not in excluded)))
    for selection in changes:
        intent = intent.with_selection(selection)
    return intent


def change_placement(snapshot: Snapshot, paths: Mapping[str, str]) -> Snapshot:
    """Adopt a new relative layout for the same Logical Inputs and Content."""
    _require_known_inputs(snapshot, paths)
    return replace(snapshot, inputs=tuple(
        replace(item, path=paths[item.id]) if item.id in paths else item for item in snapshot.inputs
    ))


def adopt_content(
    snapshot: Snapshot, revisions: Mapping[str, Content], *,
    sources: Mapping[str, tuple[Source, ...]] | None = None,
) -> Snapshot:
    """Explicitly adopt measured new bytes, retaining Logical Input identity."""
    _require_known_inputs(snapshot, revisions)
    declared = sources if sources is not None else {}
    if not set(declared) <= set(revisions):
        raise ValidationError("Sources must refer to explicitly revised Logical Inputs")
    updated = []
    for item in snapshot.inputs:
        content = revisions.get(item.id, item.content)
        if content != item.content:
            item = replace(item, sources=declared.get(item.id, (Source("local"),)), content=content)
        elif item.id in declared:
            raise ValidationError("Changing only Sources is not a Content revision")
        updated.append(item)
    return replace(snapshot, inputs=tuple(updated))


def _require_known_inputs(snapshot: Snapshot, values: Mapping[str, str | Content]) -> None:
    if not set(values) <= {item.id for item in snapshot.inputs}:
        raise OperationError(Diagnostic(ErrorCode.TARGET_NOT_FOUND, "The change includes an unknown Logical Input"))
