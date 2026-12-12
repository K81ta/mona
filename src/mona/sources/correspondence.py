"""Read correspondence across archive metadata, adopted inputs and explicit Bindings."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum

from mona.contracts.diagnostics import Diagnostic, ErrorCode, Severity
from mona.contracts.sources import (
    DistributionSet,
    ReadRelation,
    ReadRole,
    RelationBasis,
    ResolutionStatus,
)
from mona.core.binding import (
    Binding,
    BindingForest,
    compile_forest,
    effective_input_role,
)
from mona.core.canonical import ValidationError
from mona.core.intent import Request
from mona.core.models import LogicalInput, Source

from .common import concrete_coordinates

_RUN = re.compile(r"[DES]RR[0-9]+")
_ORIGIN_FIELDS = ("geo_series", "geo_sample", "archive_sample", "experiment", "run")
_READ_BINDINGS = {"Sample", "Run", "Pair", "PartialPair", "Unpaired", "TechnicalRead"}
_READ_ROLES = frozenset(ReadRole)
_BASIS_BY_SOURCE = {"archive": RelationBasis.ARCHIVE_METADATA, "filename": RelationBasis.FILENAME_INFERENCE}


class LibraryLayout(StrEnum):
    SINGLE_END = "single_end"
    PAIRED_END = "paired_end"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class SequencingReadRelation(ReadRelation):
    """Archive library layout independent of member count and individual read roles."""

    library_layout: LibraryLayout = LibraryLayout.UNKNOWN
    pair_basis: RelationBasis | None = None
    geo_samples: tuple[str, ...] = ()
    geo_series_accessions: tuple[str, ...] = ()


class ReadConfiguration(StrEnum):
    SINGLE_END = "single_end"
    PAIRED_END = "paired_end"
    PAIRED_WITH_UNPAIRED = "paired_with_unpaired"
    UNPAIRED = "unpaired"
    TECHNICAL_ONLY = "technical_only"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class DeclaredRead:
    """Analysis semantics from the caller's validated forest."""

    role: str
    binding_path: tuple[Binding, ...]

    @property
    def basis(self) -> RelationBasis:
        return RelationBasis.USER_DECLARATION

    @property
    def sample_key(self) -> str | None:
        return next((binding.sample_key for binding in self.binding_path if binding.kind == "Sample"), None)


@dataclass(frozen=True, slots=True)
class ReadMember:
    source: Source
    relation: ReadRelation
    occurrence_key: str | None = None
    suggested_path: str | None = None
    logical_input: LogicalInput | None = None
    declared: DeclaredRead | None = None


@dataclass(frozen=True, slots=True)
class ReportedPair:
    """Two archive members and the evidence for their proposed read correspondence."""

    key: str
    r1: ReadMember
    r2: ReadMember
    basis: RelationBasis


@dataclass(frozen=True, slots=True)
class ReadGroup:
    provider: str
    run: str | None
    distribution: str | None
    members: tuple[ReadMember, ...]
    library_layout: LibraryLayout
    configuration: ReadConfiguration
    pairs: tuple[ReportedPair, ...]
    unresolved: tuple[ReadMember, ...]


@dataclass(frozen=True, slots=True)
class ReadCorrespondence:
    request_key: str | None
    original_accession: str | None
    status: ResolutionStatus
    groups: tuple[ReadGroup, ...]
    diagnostics: tuple[Diagnostic, ...] = ()


def _archive_relation(source: Source) -> ReadRelation | None:
    origin = {key: source.metadata.get(key) for key in _ORIGIN_FIELDS}
    if origin["run"] is None and source.accession is not None and _RUN.fullmatch(source.accession):
        origin["run"] = source.accession
    role = source.metadata.get("read_role")
    if origin["run"] is None and role is None:
        return None
    basis = _BASIS_BY_SOURCE.get(source.metadata.get("read_role_basis", ""), RelationBasis.UNKNOWN)
    pair_key = source.metadata.get("pair_key")
    return SequencingReadRelation(
        **origin,
        role=ReadRole(role) if role in _READ_ROLES else ReadRole.UNKNOWN,
        basis=basis,
        library_layout=LibraryLayout(source.metadata.get("library_layout", "unknown")),
        pair_key=pair_key,
        pair_basis=(
            _BASIS_BY_SOURCE.get(source.metadata.get("pair_basis", ""), RelationBasis.UNKNOWN) if pair_key else None
        ),
        geo_samples=source.geo_samples,
        geo_series_accessions=source.geo_series_accessions,
    )


def _coordinate(source: Source) -> tuple[str, ...] | None:
    return concrete_coordinates(source) if source.provider != "local" else None


def _declaration(
    item: LogicalInput, forest: BindingForest, bindings: dict[str, Binding]
) -> DeclaredRead | None:
    reference = item.id
    parent = forest.parents.get(reference)
    if parent is None or bindings[parent[0]].kind not in _READ_BINDINGS:
        return None
    role = effective_input_role(item.role, parent[1])
    path = []
    while reference in forest.parents:
        reference, _ = forest.parents[reference]
        node = bindings[reference]
        if node.kind in _READ_BINDINGS:
            path.append(node)
    return DeclaredRead(role, tuple(reversed(path)))


def _pair_basis(first: ReadMember, second: ReadMember) -> RelationBasis:
    bases = {first.relation.basis, second.relation.basis}
    for relation in (first.relation, second.relation):
        if isinstance(relation, SequencingReadRelation) and relation.pair_basis is not None:
            bases.add(relation.pair_basis)
    if bases == {RelationBasis.ARCHIVE_METADATA}:
        return RelationBasis.ARCHIVE_METADATA
    if bases <= {RelationBasis.ARCHIVE_METADATA, RelationBasis.FILENAME_INFERENCE}:
        return RelationBasis.FILENAME_INFERENCE
    return RelationBasis.UNKNOWN


def _group(members: tuple[ReadMember, ...]) -> ReadGroup:
    provider, run = members[0].source.provider, members[0].relation.run
    distribution = members[0].source.distribution
    layouts: set[LibraryLayout] = set()
    by_pair_key: dict[str, list[tuple[int, ReadMember]]] = defaultdict(list)
    unresolved: set[int] = set()
    trusted_roles: set[ReadRole] = set()
    for index, member in enumerate(members):
        relation = member.relation
        if isinstance(relation, SequencingReadRelation) and relation.library_layout != LibraryLayout.UNKNOWN:
            layouts.add(relation.library_layout)
        if relation.basis is RelationBasis.ARCHIVE_METADATA and relation.role != ReadRole.UNKNOWN:
            trusted_roles.add(relation.role)
        if relation.role in {ReadRole.R1, ReadRole.R2}:
            unresolved.add(index)
            if run is not None and distribution is not None and relation.pair_key is not None:
                by_pair_key[relation.pair_key].append((index, member))
        elif relation.basis is not RelationBasis.ARCHIVE_METADATA or relation.role in {ReadRole.UNKNOWN, ReadRole.READ}:
            unresolved.add(index)

    layout = next(iter(layouts)) if len(layouts) == 1 else LibraryLayout.UNKNOWN
    archive_layout_conflict = len(layouts) > 1
    pairs = []
    for key, possibilities in sorted(by_pair_key.items()):
        if len(possibilities) != 2:
            continue
        (first_index, first), (second_index, second) = sorted(possibilities, key=lambda item: item[1].relation.role)
        if ((first.relation.role, second.relation.role) != (ReadRole.R1, ReadRole.R2)
                or _coordinate(first.source) == _coordinate(second.source)):
            continue
        basis = _pair_basis(first, second)
        if basis is RelationBasis.UNKNOWN:
            continue
        if basis is RelationBasis.ARCHIVE_METADATA:
            archive_layout_conflict |= layout is LibraryLayout.SINGLE_END
            if archive_layout_conflict:
                continue
            unresolved.difference_update((first_index, second_index))
        pairs.append(ReportedPair(key, first, second, basis))

    has_archive_pair = any(pair.basis is RelationBasis.ARCHIVE_METADATA for pair in pairs)
    if archive_layout_conflict:
        configuration = ReadConfiguration.UNKNOWN
    elif trusted_roles == {ReadRole.TECHNICAL} and not unresolved:
        configuration = ReadConfiguration.TECHNICAL_ONLY
    elif layout is LibraryLayout.PAIRED_END or has_archive_pair:
        configuration = (
            ReadConfiguration.PAIRED_WITH_UNPAIRED if ReadRole.UNPAIRED in trusted_roles
            else ReadConfiguration.PAIRED_END
        )
    elif layout is LibraryLayout.SINGLE_END or ReadRole.SINGLE in trusted_roles:
        configuration = ReadConfiguration.SINGLE_END
    elif ReadRole.UNPAIRED in trusted_roles:
        configuration = ReadConfiguration.UNPAIRED
    else:
        configuration = ReadConfiguration.UNKNOWN
    return ReadGroup(
        provider, run, distribution, members, layout, configuration, tuple(pairs),
        tuple(members[index] for index in sorted(unresolved)),
    )


def _member_sort(member: ReadMember) -> tuple[str, ...]:
    source = member.source
    return (
        source.provider, member.relation.run or "", source.distribution or "", source.accession or "",
        source.member or "", source.url or "", member.occurrence_key or "",
        member.logical_input.id if member.logical_input else "",
    )


def read_correspondence(
    resolution: DistributionSet | None = None,
    *,
    request: Request | None = None,
    inputs: Iterable[LogicalInput] = (),
    bindings: Iterable[Binding] = (),
    request_members: Iterable[str] | None = None,
) -> ReadCorrespondence:
    """Report current or recorded evidence without promoting it to an analysis Binding.

    Supply ``request_members`` with the adopted IDs for a request when the
    forest contains several requests. An archive member with several matching
    input occurrences retains them all without choosing one. Saved Sources
    preserve read roles but do not contain library layout, pair keys, or
    multiple accessions of the same GEO entity type.
    """
    if request is not None and resolution is not None and request.key != resolution.request_key:
        raise ValidationError("Read report request keys differ")
    forest = compile_forest(bindings, inputs)
    binding_by_id = {binding.id: binding for binding in forest.postorder}
    scope = forest.inputs.keys() if request_members is None else set(request_members)
    if not forest.inputs.keys() >= scope:
        raise ValidationError("Read report refers to an unknown logical input")
    items = {key: forest.inputs[key] for key in scope}
    declared = {key: _declaration(item, forest, binding_by_id) for key, item in items.items()}
    request_key = resolution.request_key if resolution is not None else request.key if request else None
    diagnostics = list(resolution.diagnostics) if resolution is not None else []
    rows: list[ReadMember] = []
    reported: set[tuple[str, tuple[str, ...]]] = set()
    if resolution is not None:
        input_by_coordinate: dict[tuple[str, ...], dict[str, LogicalInput]] = defaultdict(dict)
        for item in items.values():
            for source in item.sources:
                coordinate = _coordinate(source)
                if coordinate is not None:
                    input_by_coordinate[coordinate][item.id] = item
        for distribution in resolution.distributions:
            source = distribution.source
            relation = distribution.reads or _archive_relation(source)
            if relation is None:
                continue
            coordinate = _coordinate(source)
            matches = input_by_coordinate.get(coordinate, {}) if coordinate is not None else {}
            if len(matches) > 1:
                diagnostics.append(Diagnostic(
                    ErrorCode.SOURCE_AMBIGUOUS, "Multiple logical inputs retain this archive member.",
                    Severity.WARNING, request_key=request_key,
                ))
            item = next(iter(matches.values())) if len(matches) == 1 else None
            if item is not None and coordinate is not None:
                reported.add((item.id, coordinate))
            rows.append(ReadMember(
                source, relation, distribution.occurrence_key, distribution.suggested_path, item,
                None if item is None else declared[item.id],
            ))

    for item in items.values():
        for source in item.sources:
            coordinate = _coordinate(source)
            if coordinate is not None and (item.id, coordinate) in reported:
                continue
            relation = _archive_relation(source)
            if relation is not None or declared[item.id] is not None or item.role in _READ_ROLES:
                rows.append(ReadMember(source, relation or ReadRelation(), logical_input=item, declared=declared[item.id]))

    grouped: dict[tuple[str, str, str], list[ReadMember]] = defaultdict(list)
    groups = []
    for member in sorted(rows, key=_member_sort):
        if member.relation.run is None:
            groups.append(_group((member,)))
        else:
            grouped[(member.source.provider, member.relation.run, member.source.distribution or "")].append(member)
    groups.extend(_group(tuple(members)) for members in grouped.values())
    return ReadCorrespondence(
        request_key, request.accession if request else None,
        resolution.status if resolution is not None else ResolutionStatus.UNKNOWN,
        tuple(sorted(groups, key=lambda group: _member_sort(group.members[0]))), tuple(diagnostics),
    )
