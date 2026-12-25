"""Read-only observation of frozen Sources and the requests that adopted them."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from mona.contracts.common import ExecutionPolicy, InputScope
from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError, Severity
from mona.contracts.resolution import ChangeSet, Comparison, DiffRequest
from mona.contracts.sources import (
    DistributionSet,
    ProviderRegistry,
    ResolutionStatus,
    UpstreamObservation,
    UpstreamStatus,
)
from mona.core.canonical import canonicalize
from mona.core.intent import Intent
from mona.core.models import Source
from mona.core.snapshot import Snapshot

from .diff import UnifiedDiffEngine
from .scope import ScopeError, select_input_ids

_DEFAULT_SCOPE = InputScope()
_DEFAULT_POLICY = ExecutionPolicy()


@dataclass(frozen=True, slots=True)
class UpstreamReport:
    observations: tuple[UpstreamObservation, ...]
    catalogues: tuple[DistributionSet, ...]
    changes: ChangeSet


class UpstreamInspector:
    """Use the provider port without importing the Storage or transaction ports."""

    def __init__(self, providers: ProviderRegistry, *, diff_engine: UnifiedDiffEngine | None = None) -> None:
        self._providers = providers
        self._diff = UnifiedDiffEngine() if diff_engine is None else diff_engine

    def inspect(
        self,
        snapshot: Snapshot,
        *,
        intent: Intent | None = None,
        scope: InputScope = _DEFAULT_SCOPE,
        policy: ExecutionPolicy = _DEFAULT_POLICY,
    ) -> UpstreamReport:
        try:
            selected = select_input_ids(scope, snapshot)
        except ScopeError as exc:
            return UpstreamReport((), (), ChangeSet(Comparison.SNAPSHOT_UPSTREAM, (), (exc.diagnostic,)))
        sources: dict[str, dict[bytes, Source]] = defaultdict(dict)
        for item in snapshot.inputs:
            if item.id in selected:
                for source in item.sources:
                    sources[source.provider][_source_key(source)] = source
        observations = tuple(
            observation
            for provider, entries in sorted(sources.items())
            for observation in self._observe_provider(provider, entries, policy)
        )
        catalogues = () if intent is None or scope != _DEFAULT_SCOPE else self._observe_members(snapshot, intent, policy)
        changes = self._diff.compare(
            DiffRequest(Comparison.SNAPSHOT_UPSTREAM, scope=scope, snapshot=snapshot, upstream=observations),
            catalogues=catalogues,
        )
        return UpstreamReport(observations, catalogues, changes)

    def _observe_provider(
        self, provider: str, entries: dict[bytes, Source], policy: ExecutionPolicy,
    ) -> tuple[UpstreamObservation, ...]:
        sources = tuple(entries[key] for key in sorted(entries))
        if provider == "local":
            note = Diagnostic(ErrorCode.LOCAL_CONTENT_REQUIRED, "Local Source has no public upstream",
                              Severity.INFO)
            return _unobserved(sources, note)
        if not policy.network_allowed:
            note = Diagnostic(ErrorCode.OFFLINE, "Offline policy forbids upstream metadata requests", Severity.INFO)
            return _unobserved(sources, note)
        try:
            observed = self._providers.get(provider).inspect(sources, policy=policy)
        except OperationError as exc:
            return _unobserved(sources, exc.diagnostic)
        except KeyError:
            note = Diagnostic(ErrorCode.UNSUPPORTED_PROVIDER, "No adapter is registered for the fixed Source")
            return _unobserved(sources, note)
        except OSError:
            note = Diagnostic(ErrorCode.IO_ERROR, "Upstream metadata request failed", retryable=True)
            return _unobserved(sources, note)
        accepted = [row for row in observed if _source_key(row.source) in entries]
        returned = {_source_key(row.source) for row in accepted}
        missing = tuple(source for source in sources if _source_key(source) not in returned)
        if missing:
            note = Diagnostic(ErrorCode.RESOLUTION_INCOMPLETE,
                              "Provider did not report a result for every fixed Source", Severity.WARNING)
            accepted.extend(_unobserved(missing, note))
        return tuple(sorted(accepted, key=_observation_key))

    def _observe_members(
        self, snapshot: Snapshot, intent: Intent, policy: ExecutionPolicy,
    ) -> tuple[DistributionSet, ...]:
        """Retest only the same explicit selector as the one that adopted membership."""
        declared = {row.key: row for row in intent.requests}
        results = []
        for old in snapshot.requests:
            request = declared.get(old.key)
            if request is None or request.fingerprint != old.fingerprint:
                note = Diagnostic(
                    ErrorCode.PROJECT_CHANGED, "Intent does not supply the original adopted request selector",
                    Severity.WARNING, request_key=old.key,
                )
                results.append(DistributionSet(old.key, ResolutionStatus.UNKNOWN, (), (note,)))
                continue
            if request.provider in {"local", "url", "snapshot"}:
                continue
            if not policy.network_allowed:
                note = Diagnostic(ErrorCode.OFFLINE, "Offline policy forbids catalogue requests", Severity.INFO,
                                  request_key=old.key)
                results.append(DistributionSet(old.key, ResolutionStatus.UNKNOWN, (), (note,)))
                continue
            try:
                result = self._providers.get(request.provider).resolve(request, policy=policy)
            except OperationError as exc:
                result = DistributionSet(old.key, ResolutionStatus.UNKNOWN, (), (exc.diagnostic,))
            except KeyError:
                note = Diagnostic(ErrorCode.UNSUPPORTED_PROVIDER, "No adapter is registered for the adopted request",
                                  request_key=old.key)
                result = DistributionSet(old.key, ResolutionStatus.UNKNOWN, (), (note,))
            except OSError:
                note = Diagnostic(ErrorCode.IO_ERROR, "Upstream catalogue request failed",
                                  request_key=old.key, retryable=True)
                result = DistributionSet(old.key, ResolutionStatus.UNKNOWN, (), (note,))
            if result.request_key != old.key:
                note = Diagnostic(ErrorCode.IDENTITY_MISMATCH, "Catalogue belongs to another request",
                                  request_key=old.key)
                result = DistributionSet(old.key, ResolutionStatus.UNKNOWN, (), (note,))
            results.append(result)
        return tuple(results)


def _source_key(source: Source) -> bytes:
    return canonicalize(source.to_dict())


def _observation_key(observation: UpstreamObservation) -> tuple:
    current = observation.current
    return (
        _source_key(observation.source), observation.status.value, b"" if current is None else _source_key(current.source),
        -1 if current is None or current.evidence.size is None else current.evidence.size,
        () if current is None else tuple(sorted(
            (item.algorithm, item.checksum, item.basis.value) for item in current.evidence.checksums
        )),
        tuple(sorted(canonicalize(note.to_dict()) for note in observation.diagnostics)),
    )


def _unobserved(sources: tuple[Source, ...], note: Diagnostic) -> tuple[UpstreamObservation, ...]:
    return tuple(UpstreamObservation(source, UpstreamStatus.UNKNOWN, diagnostics=(note,)) for source in sources)
