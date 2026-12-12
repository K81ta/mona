"""Prepare and adopt in-place files using evidence from scoped adapters and Providers."""

from __future__ import annotations

import stat
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import replace
from pathlib import Path

from mona.contracts.common import ExecutionPolicy
from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError, Severity
from mona.contracts.sources import (
    AdoptionAdapter,
    AdoptionDisposition,
    AdoptionEntry,
    AdoptionFormat,
    AdoptionInput,
    AdoptionMatch,
    AdoptionPlan,
    AdoptionRelation,
    Distribution,
    EvidenceBasis,
    ProviderRegistry,
    UpstreamStatus,
)
from mona.contracts.storage import (
    FileInventory,
    InventoryEntry,
    RegistrationRequest,
    Storage,
    Visibility,
)
from mona.core.canonical import canonicalize, digest, placement_path
from mona.core.intent import Intent, Request
from mona.core.models import (
    Content,
    LogicalInput,
    LogicalInputOrigin,
    Source,
    initial_logical_input_id,
)
from mona.core.snapshot import RequestLayout, RequestResolution, Snapshot
from mona.storage.inventory import inventory_from_entries

from .adapters.fetchngs import FetchngsAdapter
from .adapters.generic import ChecksumListAdapter, DelimitedAdapter, FilesAdapter
from .adoption_files import ScopedFiles, adoption_error, root_path
from .common import canonical_provider_name, concrete_coordinates

_TRANSFORMED = frozenset({AdoptionRelation.CONVERTED, AdoptionRelation.MERGED, AdoptionRelation.RECOMPRESSED})
_CURRENT = frozenset({
    UpstreamStatus.AVAILABLE, UpstreamStatus.LOCATOR_CHANGED, UpstreamStatus.METADATA_CHANGED,
    UpstreamStatus.CHECKSUM_CHANGED, UpstreamStatus.SIZE_CHANGED, UpstreamStatus.CONTENT_CHANGED,
})
_FORMAT_ADAPTERS = {
    AdoptionFormat.FILES: FilesAdapter,
    AdoptionFormat.DELIMITED: DelimitedAdapter,
    AdoptionFormat.CHECKSUM_LIST: ChecksumListAdapter,
    AdoptionFormat.FETCHNGS_1: FetchngsAdapter,
    AdoptionFormat.FETCHNGS_2: FetchngsAdapter,
}


_source_key = concrete_coordinates


def _source_coordinates(source: Source) -> Source:
    # Archive Providers look up concrete coordinates. Adapter URLs and metadata
    # can include local labels or historical locators and do not participate.
    return Source(
        canonical_provider_name(source.provider), source.accession, source.distribution, source.member,
        source.url if source.provider == "url" else None,
    )


def _warnings(code: ErrorCode, message: str) -> tuple[Diagnostic]:
    return (Diagnostic(code, message, Severity.WARNING),)


def _request_scope(request: AdoptionInput) -> AdoptionInput:
    root = root_path(request.root)
    try:
        mode = root.lstat().st_mode
    except FileNotFoundError:
        raise adoption_error(ErrorCode.CONTENT_MISSING, "The adoption root is missing") from None
    except PermissionError:
        raise adoption_error(ErrorCode.PERMISSION_DENIED, "Permission to open the adoption root was denied") from None
    except OSError:
        raise adoption_error(ErrorCode.IO_ERROR, "The adoption root could not be opened") from None
    if stat.S_ISREG(mode) and not request.files:
        return replace(request, root=root.parent, files=(Path(root.name),))
    if not stat.S_ISDIR(mode):
        raise adoption_error(ErrorCode.INVALID_PATH, "The adoption root is not a regular file or directory")
    return replace(request, root=root)


def _entry_key(entry: AdoptionEntry) -> tuple[bytes, ...]:
    return tuple(sorted(canonicalize(source.to_dict()) for source in entry.possible_sources))


def _combine_entries(rows: Iterable[AdoptionEntry]) -> tuple[AdoptionEntry, ...]:
    indexed: dict[str, list[AdoptionEntry]] = defaultdict(list)
    for entry in rows:
        placement_path(entry.path)
        indexed[entry.path].append(entry)
    combined = []
    for path, entries in sorted(indexed.items()):
        entries.sort(key=_entry_key)
        relationships = {entry.relation for entry in entries}
        reads = {entry.reads for entry in entries if entry.reads is not None}
        transformed = relationships & _TRANSFORMED
        relation = (
            next(iter(transformed)) if len(transformed) == 1
            else AdoptionRelation.INSUFFICIENT_METADATA if relationships == {AdoptionRelation.INSUFFICIENT_METADATA}
            else AdoptionRelation.UNDETERMINED
        )
        diagnostics = tuple(dict.fromkeys(item for row in entries for item in row.diagnostics))
        if len(reads) > 1:
            diagnostics += _warnings(ErrorCode.SOURCE_AMBIGUOUS, "Adoption rows give conflicting read metadata")
        if len(transformed) > 1:
            diagnostics += _warnings(ErrorCode.SOURCE_AMBIGUOUS, "Adoption rows give conflicting transformation metadata")
        sources = {
            _source_key(item): _source_coordinates(item)
            for entry in entries for item in entry.possible_sources if item.provider != "local"
        }
        combined.append(AdoptionEntry(
            path, relation, tuple(sources[key] for key in sorted(sources)),
            tuple(sorted({evidence for row in entries for evidence in row.declared_checksums},
                         key=lambda evidence: (evidence.algorithm, evidence.checksum, evidence.basis))),
            next(iter(reads)) if len(reads) == 1 else None,
            diagnostics,
        ))
    return tuple(combined)


def _content_evidence(
    distribution: Distribution,
    *,
    size: int,
    measured: dict[str, str],
) -> bool | None:
    """True for verified equality, False for contradiction, None for missing evidence."""
    evidence = distribution.evidence
    checksums = tuple(item for item in evidence.checksums if item.basis is EvidenceBasis.CURRENT_UPSTREAM)
    if evidence.size is not None and evidence.size != size:
        return False
    if any(measured[item.algorithm] != item.checksum for item in checksums):
        return False
    if any(measured[key] != expected for key, expected in distribution.source.checksums.items()):
        return False
    if not checksums:
        return None
    if evidence.size is None and not any(item.algorithm in {"sha256", "sha512"} for item in checksums):
        return None
    return True


def _source_name(source: Source) -> str:
    if source.member:
        return Path(source.member).name
    if source.url:
        from urllib.parse import unquote, urlsplit
        return Path(unquote(urlsplit(source.url).path)).name
    return ""


def _provenance_mismatch(entry: AdoptionEntry, measured: dict[str, str], basis: EvidenceBasis) -> bool:
    expected: dict[str, set[str]] = defaultdict(set)
    for proof in entry.declared_checksums:
        if proof.basis is basis:
            expected[proof.algorithm].add(proof.checksum)
    if basis is EvidenceBasis.USER_EXPECTATION:
        return any(values != {measured[key]} for key, values in expected.items())
    return any(measured[key] not in values for key, values in expected.items())


def _local(
    entry: AdoptionEntry,
    content: Content,
    diagnostics: tuple[Diagnostic, ...] = (),
) -> AdoptionMatch:
    return AdoptionMatch(entry, AdoptionDisposition.LOCAL, content, Source("local"), diagnostics)


def _public(entry: AdoptionEntry, content: Content, distribution: Distribution) -> AdoptionMatch:
    name = _source_name(distribution.source)
    relation = AdoptionRelation.RENAMED if name and Path(entry.path).name != name else AdoptionRelation.DISTRIBUTION_MATCH
    observed = tuple(proof for proof in distribution.evidence.checksums if proof.basis is EvidenceBasis.CURRENT_UPSTREAM)
    source = replace(distribution.source, checksums={
        **distribution.source.checksums,
        **{proof.algorithm: proof.checksum for proof in observed},
    })
    entry = replace(
        entry, relation=relation, reads=distribution.reads or entry.reads,
        possible_sources=entry.possible_sources or (source,),
        declared_checksums=tuple(dict.fromkeys((*entry.declared_checksums, *observed))),
    )
    return AdoptionMatch(entry, AdoptionDisposition.PUBLIC, content, source)


class GenericAdoptionEngine:
    """Measure scoped existing bytes and prepare an in-place adoption.

    This plan reads data and metadata. It is not a transfer execution plan.
    Candidate lookup uses only concrete coordinates supplied by the adapters
    or authoritative distributions provided by the caller. URL probing
    requires explicit opt-in because it discloses the URL to its host.
    """

    def __init__(
        self,
        registry: ProviderRegistry | None = None,
        *,
        storage: Storage | None = None,
        adapters: dict[AdoptionFormat, AdoptionAdapter] | None = None,
        distributions: Iterable[Distribution] = (),
        allow_url_metadata: bool = False,
    ) -> None:
        self._registry = registry
        self._storage = storage
        self._adapters = {format: adapter() for format, adapter in _FORMAT_ADAPTERS.items()}
        self._adapters.update(adapters or {})
        self._distributions = tuple(dist for dist in distributions if dist.source.provider != "local")
        self._catalog: dict[tuple[str, str], set[tuple[str, ...]]] = defaultdict(set)
        for dist in self._distributions:
            for proof in dist.evidence.checksums:
                if proof.basis is EvidenceBasis.CURRENT_UPSTREAM:
                    self._catalog[proof.algorithm, proof.checksum].add(_source_key(dist.source))
        self._allow_url_metadata = allow_url_metadata

    def probe(self, request: AdoptionInput) -> tuple[AdoptionFormat, ...]:
        request = _request_scope(request)
        return self._probe_formats(request)[0]

    def _probe_formats(self, request: AdoptionInput) -> tuple[tuple[AdoptionFormat, ...], tuple[Diagnostic, ...]]:
        found = []
        diagnostics = []
        for format, adapter in self._adapters.items():
            probe = adapter.probe(request)
            if format in probe.formats:
                found.append(format)
                diagnostics.extend(probe.diagnostics)
        # A directory with an authoritative external layout takes priority over a
        # directory-only generic file scan. Explicit metadata retains ambiguity.
        if not request.metadata_files and any(item in {AdoptionFormat.FETCHNGS_1, AdoptionFormat.FETCHNGS_2} for item in found):
            found = [item for item in found if item is not AdoptionFormat.FILES]
        return tuple(found), tuple(dict.fromkeys(diagnostics))

    def plan(self, request: AdoptionInput, *, policy: ExecutionPolicy) -> AdoptionPlan:
        request = _request_scope(request)
        return self._plan(request, policy=policy, selections={})

    def _plan(
        self,
        request: AdoptionInput,
        *,
        policy: ExecutionPolicy,
        selections: dict[str, Source],
    ) -> AdoptionPlan:
        diagnostics = ()
        format = request.format
        if format is None:
            formats, diagnostics = self._probe_formats(request)
            if len(formats) != 1:
                code = ErrorCode.SOURCE_AMBIGUOUS if formats else ErrorCode.INVALID_ARGUMENT
                raise adoption_error(code, "Adoption input format must be selected explicitly")
            format = formats[0]
        if format not in self._adapters:
            raise adoption_error(ErrorCode.INVALID_ARGUMENT, "Unsupported adoption input format")
        batch = self._adapters[format].scan(request, format=format)
        entries = _combine_entries(batch.entries)
        files = ScopedFiles(request.root)
        observations, reasons = self._observations(entries, policy=policy)
        matches = tuple(self._match(files, entry, observations, reasons, selections.get(entry.path)) for entry in entries)
        if not matches:
            diagnostics += _warnings(ErrorCode.TARGET_NOT_FOUND, "No adoption inputs were selected")
        return AdoptionPlan(replace(request, format=format), matches, diagnostics + batch.diagnostics)

    def _observations(
        self,
        entries: tuple[AdoptionEntry, ...],
        *,
        policy: ExecutionPolicy,
    ) -> tuple[dict[tuple[str, ...], tuple[Distribution, ...]], dict[tuple[str, ...], tuple[Diagnostic, ...]]]:
        observations: dict[tuple[str, ...], tuple[Distribution, ...]] = defaultdict(tuple)
        reasons = {}
        for dist in self._distributions:
            key = _source_key(dist.source)
            observations[key] = (*observations[key], dist)
        if self._registry is None or not policy.network_allowed:
            return observations, reasons
        metadata_policy = replace(policy, allow_download=False, max_download_bytes=0)
        requested = defaultdict(dict)
        for entry in entries:
            if entry.relation in _TRANSFORMED:
                continue
            for source in entry.possible_sources:
                if source.provider != "url" or self._allow_url_metadata:
                    requested[source.provider][_source_key(source)] = source
        for name, sources in sorted(requested.items()):
            need_current = tuple(sources[key] for key in sorted(sources) if key not in observations)
            if not need_current:
                continue
            try:
                inspected = self._registry.get(name).inspect(need_current, policy=metadata_policy)
            except OperationError as exc:
                for source in need_current:
                    reasons[_source_key(source)] = (exc.diagnostic,)
                continue
            for report in inspected:
                requested_key = _source_key(report.source)
                if requested_key not in sources:
                    continue
                reasons[requested_key] = report.diagnostics
                if (
                    report.status in _CURRENT and report.current is not None
                    and _source_key(report.current.source) == requested_key
                ):
                    observations[requested_key] = (*observations[requested_key], report.current)
        return observations, reasons

    def _match(
        self,
        files: ScopedFiles,
        entry: AdoptionEntry,
        observations: dict[tuple[str, ...], tuple[Distribution, ...]],
        reasons: dict[tuple[str, ...], tuple[Diagnostic, ...]],
        selection: Source | None,
    ) -> AdoptionMatch:
        try:
            content, measured = files.measure(entry.path)
        except OperationError as exc:
            return AdoptionMatch(entry, AdoptionDisposition.UNRESOLVED, diagnostics=(exc.diagnostic,))
        if selection is not None and selection.provider == "local":
            return _local(entry, content)
        if _provenance_mismatch(entry, measured, EvidenceBasis.USER_EXPECTATION):
            return AdoptionMatch(
                entry, AdoptionDisposition.UNRESOLVED, content,
                diagnostics=_warnings(ErrorCode.CONTENT_MISMATCH, "Measured bytes differ from an explicit checksum"),
            )
        notes = ()
        if _provenance_mismatch(entry, measured, EvidenceBasis.HISTORICAL_RECORD) and entry.relation not in _TRANSFORMED:
            notes += _warnings(ErrorCode.CONTENT_MISMATCH, "Measured bytes differ from an adoption checksum record")
        if entry.relation in _TRANSFORMED:
            return _local(entry, content, _warnings(ErrorCode.LOCAL_CONTENT_REQUIRED, "The file has recorded transformation provenance"))
        if any(note.code is ErrorCode.SOURCE_AMBIGUOUS for note in entry.diagnostics):
            return AdoptionMatch(entry, AdoptionDisposition.UNRESOLVED, content, diagnostics=entry.diagnostics)
        candidates = {_source_key(source): source for source in entry.possible_sources}
        proven = {}
        unresolved = set()
        rejected = set()
        # Registry results belong to their explicitly referenced entry. A
        # caller-supplied complete distribution catalog may provide additional
        # evidence only for a file with no declared public coordinates.
        scope = set(candidates)
        if not scope:
            scope.update(key for proof in measured.items() for key in self._catalog.get(proof, ()))
        for key in scope.intersection(observations):
            rows = observations[key]
            checks = tuple(_content_evidence(row, size=content.size, measured=measured) for row in rows)
            if checks and all(value is True for value in checks):
                proven[key] = rows[0]
                candidates[key] = rows[0].source
            elif key in candidates:
                if checks and all(value is False for value in checks):
                    rejected.add(key)
                else:
                    unresolved.add(key)
        unavailable = set(candidates).difference(observations)
        unresolved.update(unavailable)
        if selection is not None:
            key = _source_key(selection)
            if key in proven:
                return _public(entry, content, proven[key])
            return AdoptionMatch(
                entry, AdoptionDisposition.UNRESOLVED, content,
                diagnostics=_warnings(ErrorCode.SOURCE_UNVERIFIED, "The selected source could not be verified"),
            )
        viable = set(proven) | unresolved
        if len(viable) > 1:
            entry = replace(
                entry, relation=AdoptionRelation.UNDETERMINED,
                possible_sources=tuple(candidates[key] for key in sorted(viable)),
            )
            return AdoptionMatch(
                entry, AdoptionDisposition.UNRESOLVED, content,
                diagnostics=notes + _warnings(ErrorCode.SOURCE_AMBIGUOUS, "Multiple concrete adoption sources remain possible"),
            )
        if len(proven) == 1:
            return _public(entry, content, next(iter(proven.values())))
        for key in sorted(unresolved):
            notes += reasons.get(key, ())
        relation = AdoptionRelation.UNDETERMINED if rejected else AdoptionRelation.INSUFFICIENT_METADATA
        if candidates:
            notes += _warnings(ErrorCode.SOURCE_UNVERIFIED, "Current distribution evidence does not establish public identity")
        return _local(replace(entry, relation=relation), content, notes)

    def choose_local(self, plan: AdoptionPlan, *, paths: Iterable[str]) -> AdoptionPlan:
        """Explicitly accept in-place local ownership for the named measured inputs."""
        selected = set(paths)
        if selected.difference(match.entry.path for match in plan.matches):
            raise adoption_error(ErrorCode.TARGET_NOT_FOUND, "A local adoption selection does not exist")
        if any(match.entry.path in selected and match.content is None for match in plan.matches):
            raise adoption_error(ErrorCode.CONTENT_MISSING, "A local adoption selection has no measured file")
        return replace(plan, matches=tuple(
            _local(match.entry, match.content, match.diagnostics)
            if match.entry.path in selected and match.content is not None else match
            for match in plan.matches
        ))

    def choose_public(
        self, plan: AdoptionPlan, *, path: str, source: Source, policy: ExecutionPolicy,
    ) -> AdoptionPlan:
        """Choose one named candidate and reverify its current evidence before accepting it."""
        old = next((match for match in plan.matches if match.entry.path == path), None)
        if old is None or _source_key(source) not in {_source_key(item) for item in old.entry.possible_sources}:
            raise adoption_error(ErrorCode.TARGET_NOT_FOUND, "The selected public adoption source was not proposed")
        fresh = self._plan(plan.request, policy=policy, selections={path: source})
        chosen = next((match for match in fresh.matches if match.entry.path == path), None)
        if chosen is None or chosen.disposition is not AdoptionDisposition.PUBLIC or chosen.content != old.content:
            raise adoption_error(ErrorCode.SOURCE_UNVERIFIED, "The selected adoption source does not match the measured file")
        return replace(plan, matches=tuple(chosen if match.entry.path == path else match for match in plan.matches))

    def inventory(self, plan: AdoptionPlan, *, placement_prefix: str | None = None) -> FileInventory:
        """Return a source-independent inventory with paths relative to the target root."""
        prefix = placement_path(placement_prefix) if placement_prefix is not None else None
        entries = tuple(
            InventoryEntry(f"{prefix}/{match.entry.path}" if prefix is not None else match.entry.path, match.content)
            for match in sorted(plan.matches, key=lambda match: match.entry.path) if match.content is not None
        )
        return inventory_from_entries(entries)

    def intent(self, plan: AdoptionPlan, *, placement_prefix: str | None = None) -> Intent:
        """Construct declarations relative to the target project while keeping the scan scope fixed."""
        prefix = placement_path(placement_prefix) if placement_prefix is not None else None
        return Intent(tuple(self._request(match, prefix) for match in _accepted(plan)))

    @staticmethod
    def _request(match: AdoptionMatch, prefix: str | None) -> Request:
        source = match.source
        assert source is not None and match.content is not None
        path = f"{prefix}/{match.entry.path}" if prefix is not None else match.entry.path
        key = "adopt-" + digest("adoption-request", path).rsplit(":", 1)[1]
        expected = {"sha256": match.content.sha256}
        if source.provider == "local":
            return Request(key, "local", path=path, expected_checksums=expected)
        if source.provider == "url":
            return Request(key, "url", url=source.url, output=path, expected_checksums=expected)
        assert source.member is not None
        return Request(
            key, source.provider, accession=source.accession, distribution=source.distribution, members=(source.member,),
            output=path, expected_checksums=expected,
        )

    def adopt(
        self, plan: AdoptionPlan, *, policy: ExecutionPolicy, placement_prefix: str | None = None,
    ) -> Snapshot:
        """Revalidate accepted data, return a complete Snapshot, and optionally register its paths."""
        matches = _accepted(plan)
        choices = {match.entry.path: match.source for match in matches if match.source is not None}
        fresh = self._plan(plan.request, policy=policy, selections=choices)
        if len(matches) != len(fresh.matches):
            raise adoption_error(ErrorCode.PROJECT_CHANGED, "The adoption membership changed after planning")
        accepted = _accepted(fresh)
        if any(
            old.entry.path != new.entry.path or old.content != new.content or old.source is None or new.source is None
            or _source_key(old.source) != _source_key(new.source)
            for old, new in zip(matches, accepted)
        ):
            raise adoption_error(ErrorCode.PROJECT_CHANGED, "An adoption input or source changed after planning")
        inputs = []
        requests = []
        intent = self.intent(fresh, placement_prefix=placement_prefix)
        for match, request in zip(accepted, intent.requests, strict=True):
            source = match.source
            assert source is not None and match.content is not None
            path = request.path or request.output
            assert path is not None
            origin = LogicalInputOrigin(request.key, source, path)
            # Reads remain evidence in the plan. Adoption does not assign analysis
            # roles or construct a Binding on the caller's behalf.
            item = LogicalInput(initial_logical_input_id(origin), path, (source,), match.content)
            inputs.append(item)
            paths = {} if request.provider == "local" else {item.id: item.path}
            layout = RequestLayout(paths, request.placement, request.output)
            requests.append(RequestResolution(request.key, request.fingerprint, (item.id,), layout))
        snapshot = Snapshot(tuple(inputs), tuple(requests), intent.fingerprint)
        if self._storage is not None:
            self._storage.register(RegistrationRequest(fresh.request.root, self.inventory(fresh), Visibility.PROJECT_PRIVATE))
        return snapshot


def _accepted(plan: AdoptionPlan) -> tuple[AdoptionMatch, ...]:
    if not plan.matches:
        raise adoption_error(ErrorCode.TARGET_NOT_FOUND, "No adoption inputs were selected")
    if any(
        match.disposition is AdoptionDisposition.UNRESOLVED or match.content is None or match.source is None
        for match in plan.matches
    ):
        reasons = tuple(
            reason for match in plan.matches if match.disposition is AdoptionDisposition.UNRESOLVED
            for reason in match.diagnostics
        )
        code = reasons[0].code if reasons else ErrorCode.RESOLUTION_INCOMPLETE
        raise adoption_error(code, "The adoption plan has unresolved inputs")
    return tuple(sorted(plan.matches, key=lambda match: match.entry.path))
