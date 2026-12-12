"""Anonymous public restoration and an independent verification report."""

from __future__ import annotations

import json
import stat
from collections import defaultdict
from dataclasses import replace
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory, gettempdir
from urllib.parse import unquote, urlsplit

from mona.contracts._projection import validate_public_json
from mona.contracts.common import ExecutionPolicy, InputScope
from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError, Severity
from mona.contracts.resolution import (
    ContentRestoration,
    PublicVerificationPlan,
    PublicVerificationReport,
    PublicVerificationRequest,
    SourceRestoration,
    SourceRestorationStatus,
)
from mona.contracts.sources import (
    ChecksumEvidence,
    DistributionEvidence,
    EvidenceBasis,
    ProviderRegistry,
    TransportLocation,
)
from mona.contracts.storage import (
    Transfer,
    TransferBudget,
    TransferRequest,
    TransferResult,
    TransferStatus,
)
from mona.core.canonical import ValidationError, canonicalize
from mona.core.models import Content, Source, source_url
from mona.core.snapshot import Snapshot
from mona.resolution.scope import select_input_ids
from mona.resolution.transfer_budget import TransferByteBudget

_UNAVAILABLE = frozenset({ErrorCode.SOURCE_UNAVAILABLE, ErrorCode.TARGET_NOT_FOUND, ErrorCode.CONTENT_MISSING})
_TIMEOUT = frozenset({ErrorCode.TRANSFER_INTERRUPTED, ErrorCode.IO_ERROR})
_TargetKey = tuple[bytes, Content]
_INCONCLUSIVE = frozenset({SourceRestorationStatus.NOT_CHECKED, SourceRestorationStatus.UNKNOWN})


def _public_policy(policy: ExecutionPolicy, request_limit: int | None = None) -> ExecutionPolicy:
    limits = [value for value in (policy.max_download_bytes, request_limit) if value is not None]
    return replace(
        policy,
        use_private_cache=False,
        use_shared_pools=False,
        write_cache=False,
        allow_copy=False,
        allow_content_change=False,
        allow_unknown_size=False,
        max_download_bytes=min(limits, default=None),
    )


def public_targets(snapshot: Snapshot, scope: InputScope) -> tuple[SourceRestoration, ...]:
    """List selected Source occurrences without querying providers or stores."""
    selected = select_input_ids(scope, snapshot)
    targets = []
    for item in snapshot.inputs:
        if item.id not in selected:
            continue
        if item.content is None:
            raise ValidationError("Public restoration requires a fixed Content pin")
        targets.extend(restoration_target(item.id, source, item.content) for source in item.sources)
    return tuple(targets)


def restoration_target(input_id: str, source: Source, content: Content) -> SourceRestoration:
    if source.provider == "local":
        status = SourceRestorationStatus.LOCAL_ONLY
        code = ErrorCode.LOCAL_CONTENT_REQUIRED
        message = "This Source requires separately supplied local data."
    elif source.checksums.get("sha256", content.sha256) != content.sha256:
        status = SourceRestorationStatus.MISMATCH
        code = ErrorCode.CONTENT_MISMATCH
        message = "The declared Source SHA-256 differs from the fixed Content pin."
    else:
        return SourceRestoration(input_id, source, content, SourceRestorationStatus.NOT_CHECKED)
    return SourceRestoration(input_id, source, content, status, diagnostics=(
        Diagnostic(code, message, Severity.INFO if status is SourceRestorationStatus.LOCAL_ONLY else Severity.ERROR,
                   logical_input_id=input_id),
    ))


def _target_key(target: SourceRestoration) -> _TargetKey:
    return canonicalize(target.source.to_dict()), target.expected


def public_download_bytes(targets: tuple[SourceRestoration, ...]) -> int:
    """Estimate one full download per distinct unverified Source and Content."""
    grouped = {_target_key(target) for target in targets if target.status is SourceRestorationStatus.NOT_CHECKED}
    return sum(content.size for _, content in grouped)


def _transfer_blockers(policy: ExecutionPolicy, expected: int) -> tuple[Diagnostic, ...]:
    if policy.max_download_bytes is not None and expected > policy.max_download_bytes:
        return (Diagnostic(ErrorCode.BUDGET_EXCEEDED, "Expected public transfer exceeds the byte limit."),)
    if policy.offline:
        return (Diagnostic(ErrorCode.OFFLINE, "Offline policy prevents independent public retrieval."),)
    if not policy.allow_download:
        return (Diagnostic(ErrorCode.DOWNLOAD_DISABLED, "The operation disables independent public retrieval."),)
    return ()


def _transportable(location: TransportLocation) -> bool:
    """Screen locators before handing them to the public-only Transfer port."""
    if location.anonymous is not True:
        return False
    try:
        url = urlsplit(location.url)
        # Anonymous providers can mint temporary URLs. Only the origin needs
        # to meet the persistent locator rules. The transfer validates DNS and redirects.
        source_url(f"{url.scheme}://{url.netloc}/")
        return (
            "#" not in location.url
            and "\\" not in location.url
            and not any(char.isspace() for char in location.url)
            and all(ord(char) >= 32 and ord(char) != 127 for char in unquote(location.url))
        )
    except (TypeError, ValueError):
        return False


def _coordinates(source: Source) -> Source:
    # Neither private annotations nor project input names are needed for locate.
    return Source(source.provider, source.accession, source.distribution, source.member, source.url)


def _failure(
    target: SourceRestoration,
    code: ErrorCode,
    received_bytes: int = 0,
) -> SourceRestoration:
    if code in _UNAVAILABLE:
        status = SourceRestorationStatus.UNAVAILABLE
        message = "No public distribution was available at this Source."
    elif code is ErrorCode.CONTENT_MISMATCH:
        status = SourceRestorationStatus.MISMATCH
        message = "Retrieved data did not match the fixed size and checksums."
    else:
        status = SourceRestorationStatus.UNKNOWN
        message = {
            ErrorCode.PRIVACY_RESTRICTION: "No permitted anonymous transport location was available.",
            ErrorCode.UNSUPPORTED_PROVIDER: "The Source provider is unavailable in this installation.",
            ErrorCode.BUDGET_EXCEEDED: "The public transfer byte limit prevented completion.",
            ErrorCode.TRANSFER_INTERRUPTED: "The public transfer was interrupted.",
        }.get(code, "An independent public transfer could not be verified.")
    return replace(target, status=status, received_bytes=received_bytes, diagnostics=(
        Diagnostic(code, message, logical_input_id=target.logical_input_id, retryable=code in _TIMEOUT),
    ))


def _locations(
    registry: ProviderRegistry, source: Source, policy: ExecutionPolicy
) -> tuple[tuple[TransportLocation, ...], ErrorCode | None]:
    try:
        provider = registry.get(source.provider)
        discovered = provider.locate(_coordinates(source), policy=policy, public_only=True)
    except OperationError as error:
        return (), error.diagnostic.code
    except OSError:
        return (), ErrorCode.IO_ERROR
    locations = tuple(location for location in discovered if _transportable(location))
    if not locations:
        return (), ErrorCode.PRIVACY_RESTRICTION if discovered else ErrorCode.SOURCE_UNAVAILABLE
    return locations, None


def _transfer_failure(result: TransferResult) -> ErrorCode:
    codes = {diagnostic.code for diagnostic in result.diagnostics}
    for code in (ErrorCode.CONTENT_MISMATCH, ErrorCode.BUDGET_EXCEEDED, ErrorCode.PRIVACY_RESTRICTION):
        if code in codes:
            return code
    if result.status is TransferStatus.INTERRUPTED:
        return ErrorCode.TRANSFER_INTERRUPTED
    if result.diagnostics:
        return result.diagnostics[0].code
    return ErrorCode.TRANSFER_FAILED


def _inspect_transfer(
    target: SourceRestoration, request: TransferRequest, result: TransferResult | None
) -> SourceRestoration:
    if result is None or result.source != request.source:
        return _failure(target, ErrorCode.TRANSFER_FAILED)
    if result.status is not TransferStatus.COMPLETE:
        return _failure(target, _transfer_failure(result), result.received_bytes)
    if result.content != target.expected:
        return replace(
            _failure(target, ErrorCode.CONTENT_MISMATCH, result.received_bytes), observed=result.content
        )
    # Transfer measures the bytes in one streaming pass. Require the measured
    # result to have been staged by this operation before counting it as public.
    try:
        staged = request.staging_path.lstat()
    except OSError:
        return _failure(target, ErrorCode.TRANSFER_FAILED, result.received_bytes)
    if (
        not stat.S_ISREG(staged.st_mode)
        or staged.st_nlink != 1
        or staged.st_size != target.expected.size
        or result.received_bytes < target.expected.size
    ):
        return _failure(target, ErrorCode.TRANSFER_FAILED, result.received_bytes)
    return replace(
        target, status=SourceRestorationStatus.VERIFIED, received_bytes=result.received_bytes, observed=result.content
    )


class _PublicTransfers:
    """A public-only pipeline that has no store or Workspace dependencies."""

    def __init__(self, providers: ProviderRegistry, transfer: Transfer, staging_parent: Path | None) -> None:
        self.providers = providers
        self.transfer = transfer
        self.staging_parent = staging_parent

    def run(
        self, targets: tuple[SourceRestoration, ...], policy: ExecutionPolicy
    ) -> tuple[tuple[SourceRestoration, ...], int, tuple[Diagnostic, ...]]:
        groups: dict[_TargetKey, list[SourceRestoration]] = defaultdict(list)
        for target in targets:
            if target.status is SourceRestorationStatus.NOT_CHECKED:
                groups[_target_key(target)].append(target)
        if not groups:
            return targets, 0, ()
        budget = TransferByteBudget(policy.max_download_bytes, allow_unknown_size=False)
        outcomes: dict[_TargetKey, SourceRestoration] = {}
        diagnostics = ()
        try:
            staging_parent = self.staging_parent
            if staging_parent is None:
                # The system temporary path can contain a filesystem alias.
                staging_parent = Path(gettempdir()).resolve(strict=True)
            with TemporaryDirectory(prefix="mona-public-", dir=staging_parent) as directory:
                transfers: dict[str, TransferRequest] = {}
                transfer_targets: dict[str, tuple[_TargetKey, SourceRestoration]] = {}
                for key, occurrences in groups.items():
                    target = occurrences[0]
                    locations, error = _locations(self.providers, target.source, policy)
                    if error is not None:
                        outcomes[key] = _failure(target, error)
                        continue
                    transfer_key = f"public-{len(transfers)}"
                    transfers[transfer_key] = TransferRequest(
                        transfer_key,
                        replace(_coordinates(target.source), checksums=target.source.checksums,
                                bsd_checksum=target.source.bsd_checksum),
                        locations=locations,
                        staging_path=Path(directory) / transfer_key,
                        expected=target.expected,
                        evidence=DistributionEvidence(
                            size=target.expected.size,
                            checksums=tuple(
                                ChecksumEvidence(algorithm, checksum, EvidenceBasis.HISTORICAL_RECORD)
                                for algorithm, checksum in sorted(target.source.checksums.items())
                            ),
                        ),
                        public_only=True,
                    )
                    transfer_targets[transfer_key] = (key, target)
                if transfers:
                    self._acquire(transfers, transfer_targets, outcomes, policy, budget)
        except OSError:
            diagnostics = (Diagnostic(ErrorCode.IO_ERROR, "Isolated public staging failed."),)
            for key, occurrences in groups.items():
                outcomes.setdefault(key, _failure(occurrences[0], ErrorCode.IO_ERROR))
        rows = []
        accounted: set[_TargetKey] = set()
        for target in targets:
            key = _target_key(target)
            result = outcomes.get(key) if target.status is SourceRestorationStatus.NOT_CHECKED else None
            if result is None:
                rows.append(target)
                continue
            rows.append(replace(
                result,
                logical_input_id=target.logical_input_id,
                received_bytes=0 if key in accounted else result.received_bytes,
                diagnostics=tuple(replace(message, logical_input_id=target.logical_input_id)
                                  for message in result.diagnostics),
            ))
            accounted.add(key)
        return tuple(rows), budget.consumed_bytes, diagnostics

    def _acquire(
        self,
        transfers: dict[str, TransferRequest],
        targets: dict[str, tuple[_TargetKey, SourceRestoration]],
        outcomes: dict[_TargetKey, SourceRestoration],
        policy: ExecutionPolicy,
        budget: TransferBudget,
    ) -> None:
        error = None
        results: tuple[TransferResult, ...] = ()
        try:
            results = tuple(self.transfer.acquire(tuple(transfers.values()), policy=policy, budget=budget))
        except OperationError as exc:
            error = exc.diagnostic.code
        except OSError:
            error = ErrorCode.IO_ERROR
        by_key = {result.key: result for result in results}
        if (
            len(by_key) != len(results)
            or not by_key.keys() <= transfers.keys()
            or sum(result.received_bytes for result in results) > budget.consumed_bytes
        ):
            error = ErrorCode.TRANSFER_FAILED
        for transfer_key, (key, target) in targets.items():
            outcomes[key] = (
                _failure(target, error) if error is not None
                else _inspect_transfer(target, transfers[transfer_key], by_key.get(transfer_key))
            )


def _content_results(
    rows: tuple[SourceRestoration, ...],
) -> tuple[tuple[ContentRestoration, ...], bool | None]:
    if not rows:
        return (), False
    by_content: dict[Content, list[SourceRestoration]] = defaultdict(list)
    by_input: dict[str, set[SourceRestorationStatus]] = defaultdict(set)
    for row in rows:
        by_content[row.expected].append(row)
        by_input[row.logical_input_id].add(row.status)
    output = []
    for content, members in sorted(by_content.items(), key=lambda pair: pair[0].id):
        statuses = {member.status for member in members}
        restored = True if SourceRestorationStatus.VERIFIED in statuses else None if statuses & _INCONCLUSIVE else False
        output.append(ContentRestoration(
            content, restored, tuple(sorted({member.logical_input_id for member in members})),
            tuple(diagnostic for member in members for diagnostic in member.diagnostics) if restored is not True else (),
        ))
    if {SourceRestorationStatus.LOCAL_ONLY} in by_input.values() or any(
        item.publicly_restored is False for item in output
    ):
        return tuple(output), False
    return tuple(output), None if any(item.publicly_restored is None for item in output) else True


class IndependentPublicVerifier:
    """Implement PublicVerifier with anonymous provider and Transfer ports."""

    def __init__(
        self,
        providers: ProviderRegistry,
        transfer: Transfer,
        *,
        policy: ExecutionPolicy | None = None,
        staging_parent: Path | None = None,
        product_version: str | None = None,
    ) -> None:
        self._pipeline = _PublicTransfers(providers, transfer, staging_parent)
        self._configured_policy = policy
        self._policy = _public_policy(policy or ExecutionPolicy())
        self._product_version = product_version

    def for_execution(
        self, *, policy: ExecutionPolicy, staging_parent: Path | None
    ) -> IndependentPublicVerifier:
        """Apply operation policy inside a caller-authorized private staging location."""
        configured = self._configured_policy
        if configured is not None:
            limits = tuple(
                limit for limit in (policy.max_download_bytes, configured.max_download_bytes) if limit is not None
            )
            policy = replace(
                policy,
                offline=policy.offline or configured.offline,
                allow_download=policy.allow_download and configured.allow_download,
                max_download_bytes=min(limits, default=None),
                concurrency=min(policy.concurrency, configured.concurrency),
            )
        return IndependentPublicVerifier(
            self._pipeline.providers, self._pipeline.transfer, policy=policy,
            staging_parent=staging_parent, product_version=self._product_version,
        )

    def publisher(self):
        """Apply the same anonymous connections to public Source rebinding."""
        from .publishing import SourcePublisher

        return SourcePublisher(self._pipeline.providers, self._pipeline.transfer, staging_parent=self._pipeline.staging_parent)

    def plan(self, request: PublicVerificationRequest) -> PublicVerificationPlan:
        targets = public_targets(request.snapshot, request.scope)
        expected = public_download_bytes(targets)
        policy = _public_policy(self._policy, request.max_download_bytes)
        if not targets:
            diagnostics = (Diagnostic(ErrorCode.INVALID_SELECTION, "Public verification requires at least one input."),)
        elif any(target.status is SourceRestorationStatus.NOT_CHECKED for target in targets):
            diagnostics = _transfer_blockers(policy, expected)
        else:
            diagnostics = ()
        return PublicVerificationPlan(request, targets, expected, diagnostics)

    def verify(self, plan: PublicVerificationPlan) -> PublicVerificationReport:
        current = self.plan(plan.request)
        if current != plan:
            raise OperationError(Diagnostic(ErrorCode.APPROVAL_MISMATCH, "Public verification plan was altered."))
        diagnostics = current.diagnostics
        if diagnostics:
            rows = tuple(
                replace(target, diagnostics=tuple(
                    replace(message, logical_input_id=target.logical_input_id) for message in diagnostics
                )) if target.status is SourceRestorationStatus.NOT_CHECKED else target
                for target in current.targets
            )
            received = 0
        else:
            rows, received, diagnostics = self._pipeline.run(
                current.targets, _public_policy(self._policy, current.request.max_download_bytes)
            )
        contents, publicly_restored = _content_results(rows)
        local_only = {row.logical_input_id for row in rows if row.status is SourceRestorationStatus.LOCAL_ONLY}
        other_sources = {row.logical_input_id for row in rows if row.status is not SourceRestorationStatus.LOCAL_ONLY}
        diagnostics += tuple(
            Diagnostic(ErrorCode.LOCAL_CONTENT_REQUIRED, "No public Source was declared for this input.",
                       logical_input_id=logical_id)
            for logical_id in sorted(local_only - other_sources)
        )
        if rows and publicly_restored is False:
            diagnostics += (Diagnostic(ErrorCode.PUBLIC_RESTORE_FAILED, "The selected dataset is not publicly restorable."),)
        request = current.request
        return PublicVerificationReport(
            request.snapshot.snapshot_id,
            request.snapshot.dataset_id,
            datetime.now(UTC).isoformat(),
            self._product_version or version("mona-biodata"),
            request.scope,
            rows,
            contents,
            publicly_restored,
            received,
            diagnostics,
        )


def public_verification_dict(report: PublicVerificationReport) -> dict:
    """Project a report into JSON data without runtime URLs or credentials."""
    local_only = {
        row.logical_input_id for row in report.sources if row.status is SourceRestorationStatus.LOCAL_ONLY
    } - {
        row.logical_input_id for row in report.sources if row.status is not SourceRestorationStatus.LOCAL_ONLY
    }
    failed = local_only.union(*(
        set(row.logical_input_ids) for row in report.contents if row.publicly_restored is False
    ))
    unresolved = {
        logical_id
        for row in report.contents if row.publicly_restored is None
        for logical_id in row.logical_input_ids if logical_id not in failed
    }
    projected = {
        "schema": "mona.public-verification/1",
        "snapshot_id": report.snapshot_id,
        "dataset_id": report.dataset_id,
        "checked_at": report.checked_at,
        "product_version": report.product_version,
        "scope": {
            "all_inputs": report.scope.all_inputs,
            "include": [{"kind": row.kind.value, "value": row.value} for row in report.scope.include],
            "exclude": [{"kind": row.kind.value, "value": row.value} for row in report.scope.exclude],
        },
        "publicly_restored": report.publicly_restored,
        "received_bytes": report.received_bytes,
        "failed_inputs": sorted(failed),
        "unresolved_inputs": sorted(unresolved),
        "sources": [
            {
                "logical_input_id": row.logical_input_id,
                "source": _coordinates(row.source).to_dict(),
                "expected": row.expected.to_dict(),
                "status": row.status.value,
                "received_bytes": row.received_bytes,
                "observed": row.observed.to_dict() if row.observed is not None else None,
                "diagnostics": [diagnostic.to_dict() for diagnostic in row.diagnostics],
            }
            for row in report.sources
        ],
        "contents": [
            {
                "content": row.content.to_dict(),
                "publicly_restored": row.publicly_restored,
                "logical_input_ids": list(row.logical_input_ids),
                "diagnostics": [diagnostic.to_dict() for diagnostic in row.diagnostics],
            }
            for row in report.contents
        ],
        "diagnostics": [diagnostic.to_dict() for diagnostic in report.diagnostics],
    }
    validate_public_json(projected)
    return projected


def dumps_public_verification(report: PublicVerificationReport) -> bytes:
    return (
        json.dumps(public_verification_dict(report), ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False)
        + "\n"
    ).encode("utf-8")
