"""Assess assembly evidence for explicit reference Bindings or reference Selections."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from itertools import combinations, product

from mona.core.binding import Binding, Child, validate_forest
from mona.core.canonical import ValidationError
from mona.core.models import LogicalInput, Selection, Source, validate_selections

_ACCESSION = re.compile(r"(gc[af])_([0-9]{9})(?:\.([1-9][0-9]*))?")
_GRC_NAME = re.compile(r"(grc[hmz])([0-9]+)(?:\.p([0-9]+))?")
_VERSIONED_NAME = re.compile(r"([a-z][a-z0-9_-]*?)[-_.]?([0-9]+(?:\.[0-9]+)+)(?:\.p([0-9]+))?")
_REFERENCE_KINDS = {"ReferenceSet", "PartialReferenceSet"}
_PLACEHOLDERS = {"-", "na", "n/a", "none", "null", "unknown", "unspecified"}


class AssemblyStatus(StrEnum):
    MATCH = "match"
    MISMATCH = "mismatch"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class AssemblyComparison:
    first: LogicalInput
    second: LogicalInput
    status: AssemblyStatus


@dataclass(frozen=True, slots=True)
class ReferenceMember:
    role: str
    logical_input: LogicalInput


@dataclass(frozen=True, slots=True)
class ReferenceSetAssessment:
    association: Binding | Selection
    members: tuple[ReferenceMember, ...]
    comparisons: tuple[AssemblyComparison, ...]
    status: AssemblyStatus


def _normalized(value: str | None) -> str:
    return " ".join((value or "").casefold().split())


def _assembly_name(metadata: Mapping[str, str]) -> str:
    value = _normalized(metadata.get("assembly"))
    return "" if value in _PLACEHOLDERS else value


def _accession(metadata: Mapping[str, str]) -> re.Match[str] | None:
    return _ACCESSION.fullmatch(_normalized(metadata.get("assembly_accession"))) or (
        _ACCESSION.fullmatch(_assembly_name(metadata))
    )


def _named_version(name: str) -> re.Match[str] | None:
    return _GRC_NAME.fullmatch(name) or _VERSIONED_NAME.fullmatch(name)


def _compare_sources(first: Source, second: Source) -> AssemblyStatus:
    left, right = first.metadata, second.metadata
    left_accession, right_accession = _accession(left), _accession(right)
    if left_accession and right_accession and left_accession[1] == right_accession[1]:
        if left_accession[2] != right_accession[2]:
            return AssemblyStatus.MISMATCH
        if left_accession[3] and right_accession[3]:
            return AssemblyStatus.MATCH if left_accession[3] == right_accession[3] else AssemblyStatus.MISMATCH

    left_name, right_name = _assembly_name(left), _assembly_name(right)
    left_build, right_build = _named_version(left_name), _named_version(right_name)
    left_organism = _normalized(left.get("organism", "").replace("_", " "))
    right_organism = _normalized(right.get("organism", "").replace("_", " "))
    same_organism = bool(left_organism) and left_organism == right_organism
    if left_organism and right_organism and not same_organism:
        return AssemblyStatus.UNKNOWN
    if (left_build and right_build and left_build[1] == right_build[1]
            and (same_organism or (_GRC_NAME.fullmatch(left_name) and _GRC_NAME.fullmatch(right_name)))):
        if left_build[2] != right_build[2] or (left_build[3] and right_build[3] and left_build[3] != right_build[3]):
            return AssemblyStatus.MISMATCH
        if left_build[3] == right_build[3]:
            return AssemblyStatus.MATCH
    elif left_name and left_name == right_name and not _ACCESSION.fullmatch(left_name) and same_organism:
        return AssemblyStatus.MATCH
    return AssemblyStatus.UNKNOWN


def compare_assemblies(first: LogicalInput | Source, second: LogicalInput | Source) -> AssemblyStatus:
    """Compare reported assemblies without interpreting filenames or sequence content.

    Versioned accessions in the same namespace provide directly comparable
    evidence. Comparable assembly names can establish a match or mismatch
    when accession evidence cannot. Conflicting Sources leave the result unknown.
    A match establishes agreement of the recorded metadata only.
    """
    left = first.sources if isinstance(first, LogicalInput) else (first,)
    right = second.sources if isinstance(second, LogicalInput) else (second,)
    statuses = {_compare_sources(*pair) for pair in product(left, right)} - {AssemblyStatus.UNKNOWN}
    return next(iter(statuses)) if len(statuses) == 1 else AssemblyStatus.UNKNOWN


def bind_reference_set(
    binding_id: str,
    members: Iterable[tuple[str, LogicalInput]],
    *,
    label: str | None = None,
) -> Binding:
    """Create and validate a reference Binding from the caller's explicit roles."""
    members = tuple(members)
    binding = Binding(binding_id, "ReferenceSet", tuple(Child(role, item.id) for role, item in members), label=label)
    validate_forest((binding,), (item for _, item in members))
    return binding


def reference_set(association: Binding | Selection, inputs: Iterable[LogicalInput]) -> ReferenceSetAssessment:
    """Assess a declared reference relationship or a plain Selection read-only."""
    inputs = tuple(inputs)
    input_by_id = {item.id: item for item in inputs}
    if isinstance(association, Binding) and association.kind in _REFERENCE_KINDS:
        validate_forest((association,), inputs)
        members = tuple(ReferenceMember(child.role, input_by_id[child.ref]) for child in association.children)
    elif isinstance(association, Selection):
        validate_forest((), inputs)
        validate_selections((association,), inputs)
        members = tuple(ReferenceMember(input_by_id[key].role, input_by_id[key]) for key in association.members)
    else:
        raise ValidationError("A reference assessment requires a ReferenceSet Binding or Selection")

    comparisons = tuple(
        AssemblyComparison(first.logical_input, second.logical_input, compare_assemblies(first.logical_input, second.logical_input))
        for first, second in combinations(members, 2)
    )
    statuses = {comparison.status for comparison in comparisons}
    if AssemblyStatus.MISMATCH in statuses:
        status = AssemblyStatus.MISMATCH
    elif statuses == {AssemblyStatus.MATCH}:
        status = AssemblyStatus.MATCH
    else:
        status = AssemblyStatus.UNKNOWN
    return ReferenceSetAssessment(association, members, comparisons, status)
