"""Translate user-facing request, path and relationship selectors."""

from __future__ import annotations

import re

from mona.contracts.common import InputScope, Selector, SelectorKind


def input_selector(value: str) -> Selector:
    prefix, sep, member = value.partition(":")
    explicit = {
        "request": SelectorKind.REQUEST,
        "path": SelectorKind.PATH,
        "run": SelectorKind.RUN,
        "sample": SelectorKind.SAMPLE,
        "selection": SelectorKind.SELECTION,
        "reference-set": SelectorKind.REFERENCE_SET,
    }
    if sep and prefix in explicit:
        return Selector(explicit[prefix], member)
    if re.fullmatch(r"[SED]RR[0-9]+", value, re.IGNORECASE):
        return Selector(SelectorKind.RUN, value.upper())
    return Selector(SelectorKind.INPUT, value)


def input_scope(args, *, extra=()) -> InputScope:
    selectors = [
        *(input_selector(value) for value in (*getattr(args, "input", ()), *extra)),
    ]
    for attr, kind in (
        ("selection", SelectorKind.SELECTION),
        ("path", SelectorKind.PATH),
        ("request", SelectorKind.REQUEST),
        ("run", SelectorKind.RUN),
        ("sample", SelectorKind.SAMPLE),
        ("reference_set", SelectorKind.REFERENCE_SET),
    ):
        selectors.extend(Selector(kind, value) for value in getattr(args, attr, ()))
    excluded = [
        *(input_selector(value) for value in getattr(args, "exclude_input", ())),
        *(
            Selector(SelectorKind.SELECTION, value)
            for value in getattr(args, "exclude_selection", ())
        ),
    ]
    return InputScope(
        not selectors, tuple(dict.fromkeys(selectors)), tuple(dict.fromkeys(excluded))
    )
