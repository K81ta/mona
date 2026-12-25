"""Project execution, status and difference projections for the command line."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import asdict
from shlex import quote

from mona.contracts.cli import ChangeDelta, OperationStatus
from mona.contracts.common import CompletenessStatus, InputScope, ProjectFiles
from mona.contracts.diagnostics import ErrorCode, Severity
from mona.contracts.resolution import (
    ApprovalLimits,
    Comparison,
    DiffRequest,
    PlanOperation,
)
from mona.contracts.storage import PlacementAction, PlacementMode, ReleasePlan
from mona.core.canonical import ValidationError, relative_path
from mona.core.state import PlacementMethod, Verification
from mona.resolution.planning import Acquisition
from mona.resolution.scope import select_input_ids

from .context import absolute, explicit_snapshot
from .result import Result, error
from .scopes import input_scope, input_selector

_COMPLETE = CompletenessStatus.COMPLETE
_UNKNOWN = CompletenessStatus.UNKNOWN
_UNAVAILABLE = {
    PlacementAction.UNAVAILABLE,
    PlacementAction.CONFLICT,
    PlacementAction.SKIP_RELEASED,
}
_INDETERMINATE = {
    ErrorCode.OFFLINE,
    ErrorCode.UNKNOWN_SIZE,
    ErrorCode.SOURCE_UNVERIFIED,
}
_UNRESOLVED = {
    ErrorCode.RESOLUTION_INCOMPLETE,
    ErrorCode.UNPINNED_INPUT,
    ErrorCode.SOURCE_AMBIGUOUS,
}
_NAMES = {
    "sync": "Synchronized",
    "restore": "Restored",
    "materialize": "Placed",
    "verify": "Verified",
    "update": "Updated",
    "resolve": "Resolved",
    "resume": "Resumed",
}


def _errors(diagnostics):
    return tuple(item for item in diagnostics if item.severity is Severity.ERROR)


def _change_rows(changes):
    return tuple(
        {
            "comparison": group.comparison.value,
            "kind": item.kind.value,
            "field": item.field,
            "logical_input_id": item.logical_input_id,
            "request_key": item.request_key,
            "before": asdict(item.before),
            "after": asdict(item.after),
            "diagnostics": [diagnostic.to_dict() for diagnostic in item.diagnostics],
        }
        for group in changes
        for item in group.changes
    )


def _project_summary(project):
    if project is None:
        return None
    pending = project.pending
    intent = project.intent
    snapshot = project.snapshot
    return {
        "requests": None if intent is None else len(intent.requests),
        "intent_fingerprint": None if intent is None else intent.fingerprint,
        "snapshot_id": None if snapshot is None else snapshot.snapshot_id,
        "dataset_id": None if snapshot is None else snapshot.dataset_id,
        "pinned_inputs": (
            len(pending.inputs) - len(pending.unpinned)
            if pending is not None
            else len(snapshot.inputs)
            if snapshot
            else None
        ),
        "pending_id": pending.pending_id if pending else None,
        "pending_record_id": pending.record_id if pending else None,
        "pending_inputs": len(pending.inputs) if pending else 0,
        "unpinned_inputs": len(pending.unpinned) if pending else 0,
    }


def _bytes(value):
    return "unknown" if value is None else f"{value:,} bytes"


def _report_status(diagnostics, *, progress=False, unresolved=False, unknown=False):
    errors = _errors(diagnostics)
    if progress and (errors or unresolved or unknown):
        return OperationStatus.PARTIAL
    if errors:
        codes = {item.code for item in errors}
        if codes <= _INDETERMINATE:
            return OperationStatus.UNKNOWN
        if codes <= _UNRESOLVED:
            return OperationStatus.UNRESOLVED
        return OperationStatus.FAILED
    if unknown:
        return OperationStatus.UNKNOWN
    return OperationStatus.UNRESOLVED if unresolved else OperationStatus.SUCCESS


def _settings(context, args, *, extra=()):
    given = getattr(args, "snapshot", None)
    method = getattr(args, "method", None)
    target = getattr(args, "target", None)
    return {
        "snapshot": explicit_snapshot(given, expected_id=getattr(args, "expected_snapshot_id", None)),
        "target": absolute(target) if target else None,
        "scope": input_scope(args, extra=extra),
        "policy": context.policy(args),
        "mode": PlacementMode.STRICT
        if getattr(args, "exact", False)
        else PlacementMode.NORMAL,
        "method": PlacementMethod(method) if method else None,
    }


def _plan_result(plan, *, is_status=False, approval=None, snapshot_path=None):
    current = _project_summary(plan.request.project)
    assessment = {item.logical_input_id: item for item in plan.assessment.inputs}
    by_input = defaultdict(list)
    change_rows = _change_rows(plan.changes)
    for row in change_rows:
        by_input[row["logical_input_id"]].append(row)
    rows = tuple(
        {
            "logical_input_id": item.logical_input_id,
            "request_key": item.request_key,
            "path": item.path,
            "transition": item.transition.value,
            "action": assessment[item.logical_input_id].action.value
            if item.logical_input_id in assessment
            else None,
            "size": assessment[item.logical_input_id].size
            if item.logical_input_id in assessment
            else None,
            "changes": by_input[item.logical_input_id],
            "diagnostics": [
                diag.to_dict() for diag in assessment[item.logical_input_id].diagnostics
            ]
            if item.logical_input_id in assessment
            else [],
        }
        for item in plan.semantics.inputs
    )
    counts = Counter(row.action for row in plan.assessment.inputs)
    available = counts[Acquisition.PLACED]
    released = counts[Acquisition.RELEASED]
    missing = len(plan.assessment.inputs) - available - released
    active = plan.request.project
    changed_intent = bool(
        is_status and active is not None and active.intent is not None and active.pending is None
        and (active.snapshot is not None or active.intent.requests)
        and active.intent.fingerprint != (active.snapshot.intent_fingerprint if active.snapshot else None)
    )
    empty_workspace = bool(
        is_status and active is not None and active.intent is None and active.snapshot is None
    )
    unknown_membership = changed_intent or empty_workspace
    totals = asdict(plan.totals)
    observed = {
        "available_inputs": available,
        "missing_inputs": missing,
        "released_inputs": released,
        "acquisition_counts": {key.value: value for key, value in counts.items()},
    }
    data = {
        **totals, **(current or {}), **observed,
        "changes": len(change_rows),
        "completeness": asdict(plan.completeness),
        "plan_id": plan.semantics.id,
    }
    if is_status:
        scope = ("pending" if active is not None and active.pending is not None else
                 "snapshot" if plan.request.snapshot is not None or (active is not None and active.snapshot is not None)
                 else "none")
        data["assessed"] = {"scope": scope, **totals, **observed}
        data["intended_scope_resolved"] = not unknown_membership
    if unknown_membership:
        # The adopted subset may be perfectly measured even when unresolved
        # Intent can add, remove, or replace members outside the assessment.
        for key in (*observed, *totals):
            if key not in {"blockers", "unresolved_changes"}:
                data[key] = None
    if approval is not None:
        data["approval_id"] = approval.id

    pending = bool(current and current["pending_inputs"] and plan.completeness.snapshot is not _COMPLETE)
    status = _report_status(
        plan.diagnostics, progress=bool(pending and current["pinned_inputs"]),
        unresolved=unknown_membership or (is_status and pending),
    )
    steps = ()
    if empty_workspace:
        steps = ("mona init",)
    elif pending and is_status:
        steps = ("mona resume",)
    elif changed_intent or (active is not None and not is_status and not _errors(plan.diagnostics)):
        steps = ("mona sync",)
    elif is_status and missing:
        steps = ("mona sync" if active is not None else f"mona restore {quote(snapshot_path or 'SNAPSHOT')}",)
    elif is_status and active is not None and active.intent is not None and not active.intent.requests:
        steps = ("mona add ACCESSION",)
    if is_status and released:
        filename = quote(snapshot_path or str(active.files.root / active.files.snapshot))
        target = quote(str(plan.request.target or active.files.root))
        steps += (
            (f"When the pinned bytes are available, use mona restore {filename} "
            f"--input INPUT --target {target} to place a released input again."),
        )

    availability = f"{available} available, {missing} missing, {released} intentionally released"
    if unknown_membership:
        if data["assessed"]["scope"] == "none":
            availability = "Current Intent totals are unknown. No adopted definition to assess"
        else:
            availability = f"Current Intent totals are unknown. Assessed Snapshot: {availability}"
    costs = f"{_bytes(data['new_download_bytes'])} to download, {_bytes(data['reusable_bytes'])} reusable"
    message = f"{availability}. {costs}. {len(change_rows)} change(s), {plan.totals.blockers} blocker(s)."
    if approval is not None:
        message += f" Approval {approval.id}."
    return Result(
        data,
        message,
        status,
        plan.diagnostics,
        next_steps=steps,
        items=(*rows, *by_input[None]),
    )


def _plan(context, args):
    selected = _settings(context, args)
    engine = context.engine
    if args.command == "status":
        if args.approval:
            raise error(
                ErrorCode.INVALID_ARGUMENT, "Status does not execute an approved plan."
            )
        return _plan_result(engine.status(**selected), is_status=True, snapshot_path=args.snapshot)
    requested = getattr(args, "operation", None)
    default = (
        PlanOperation.RESTORE
        if selected["snapshot"] is not None
        else PlanOperation.SYNC
    )
    if args.command == "update":
        default = PlanOperation.UPDATE
    operation = (
        PlanOperation(requested) if requested and requested != "resume" else default
    )
    if operation is PlanOperation.UPDATE:
        selected.update(_rebindings(context, args))
    elif getattr(args, "rebind", ()) or getattr(args, "rebind_member", ()):
        raise error(ErrorCode.INVALID_ARGUMENT, "Source rebinding requires an update.")
    if args.command == "resume" or requested == "resume":
        planned = engine.plan_resume(**selected)
    else:
        planned = engine.plan(operation, **selected)
    approval = None
    if getattr(args, "approve", False):
        if args.max_download_bytes is None:
            raise error(
                ErrorCode.INVALID_ARGUMENT,
                "Set an explicit --max-download-bytes limit to approve a plan.",
            )
        approval = engine.approve(
            planned,
            limits=ApprovalLimits(
                args.max_download_bytes,
                args.max_additional_storage_bytes,
                args.max_temporary_bytes,
            ),
        )
    return _plan_result(planned, approval=approval)


def _rebindings(context, args):
    if not (args.rebind or args.rebind_member):
        return {}
    snapshot = context.engine.load_project().snapshot
    if snapshot is None:
        raise error(ErrorCode.INVALID_SNAPSHOT, "There is no fixed Snapshot to rebind.")
    selectors = tuple(dict.fromkeys(map(input_selector, args.rebind)))
    ids = select_input_ids(InputScope(False, selectors), snapshot) if selectors else ()
    pairs = {}
    for mapping in args.rebind_member:
        target, separator, member = mapping.partition("=")
        try:
            if not target or not separator:
                raise ValidationError("Missing explicit Source mapping")
            relative_path(member)
        except ValidationError:
            raise error(ErrorCode.INVALID_ARGUMENT, "Use --rebind-member INPUT=MEMBER with an exact member path.") from None
        matches = select_input_ids(InputScope(False, (input_selector(target),)), snapshot)
        if len(matches) != 1:
            raise error(ErrorCode.INVALID_ARGUMENT, "An explicit Source mapping requires exactly one prior input.")
        item_id, = matches
        if item_id in pairs:
            raise error(ErrorCode.INVALID_ARGUMENT, "A logical input can have only one explicit Source mapping.")
        pairs[item_id] = member
    return {"rebind_ids": tuple(sorted(ids)), "rebind_members": tuple(sorted(pairs.items()))}


def _result(context, args):
    selected = _settings(context, args)
    snapshot = selected["snapshot"]
    engine = context.engine
    before = (
        engine.load_project(recover=args.command != "verify")
        if snapshot is None
        else None
    )
    if before is not None:
        selected["project"] = before
    selected["approval_id"] = args.approval
    if args.command == "resolve":
        outcome = engine.resolve(**selected)
    elif args.command == "resume":
        outcome = engine.resume(**selected)
    elif args.command == "verify":
        outcome = engine.verify(**selected)
    else:
        if args.command == "update":
            selected.update(_rebindings(context, args))
        outcome = engine.execute(PlanOperation(args.command), **selected)
    current = _project_summary(outcome.project)
    old = _project_summary(before)
    if snapshot is not None:
        fixed = {"snapshot_id": snapshot.snapshot_id, "dataset_id": snapshot.dataset_id}
        current = old = fixed

    placements = (
        outcome.materialization.placements
        if outcome.materialization is not None
        else ()
    )
    placed = sum(item.action not in _UNAVAILABLE for item in placements)
    delta_rows = _change_rows(outcome.changes)
    assessment_rows = tuple({**row, "phase": "assessment"} for row in _change_rows(outcome.assessment_changes))
    per_input = defaultdict(list)
    for diagnostic in outcome.diagnostics:
        per_input[diagnostic.logical_input_id].append(diagnostic.to_dict())
    rows = tuple(
        {
            "logical_input_id": item.logical_input_id,
            "path": item.path,
            "action": item.action.value,
            "release_cleared": item.release_cleared,
            "method": item.method.value if item.method is not None else None,
            "content": item.content.to_dict() if item.content is not None else None,
            "diagnostics": per_input.pop(item.logical_input_id, []),
        }
        for item in placements
    )
    rows += tuple(
        {
            "logical_input_id": row.logical_input_id,
            "path": row.path,
            "availability": row.result.availability.value,
            "verification": row.result.verification.value,
            "expected": row.result.expected.to_dict(),
            "measured": row.result.measured.to_dict() if row.result.measured is not None else None,
            "available": [{"path": str(location.path), "tier": location.tier.value} for location in row.available],
            "diagnostics": per_input.pop(row.logical_input_id, []),
        }
        for row in outcome.verifications
    )
    rows += tuple(
        {"logical_input_id": identity, "diagnostics": items}
        for identity, items in per_input.items()
        if identity is not None
    )
    pending = bool(current and current.get("pending_inputs"))
    new_pending = pending and (old is None or current["pending_record_id"] != old["pending_record_id"])
    verified = sum(row.result.verification is Verification.VERIFIED for row in outcome.verifications)
    progress = bool(placed or verified or (new_pending and current["pinned_inputs"]))
    relevant = outcome.completeness
    unresolved = (
        (pending and args.command != "verify")
        or relevant.selection is not _COMPLETE
        or bool(outcome.unplaced_inputs)
        or (args.command == "verify" and relevant.integrity is not _COMPLETE)
        or (
            args.command in {"sync", "resume", "update"}
            and relevant.snapshot is not _COMPLETE
        )
    )
    unknown = relevant.selection is _UNKNOWN or (
        args.command == "verify" and relevant.integrity is _UNKNOWN
    )
    status = _report_status(
        outcome.diagnostics, progress=progress, unresolved=unresolved, unknown=unknown
    )
    steps = ("mona resume",) if pending else ()
    if before is not None and args.command == "verify" and any(
        note.code is ErrorCode.CONTENT_MISMATCH for note in outcome.diagnostics
    ):
        steps = ("Use mona repair --input INPUT --backup PATH --source FILE to restore a verified pin.",
                 "Use mona update --allow-content-change to adopt changed bytes from a declared source.")
    data = {
        **(current or {}),
        "received_bytes": outcome.received_bytes,
        "materialized_inputs": placed if outcome.materialization else None,
        "unplaced_inputs": outcome.unplaced_inputs,
        "verified_inputs": verified if args.command == "verify" else None,
        "changes": len(delta_rows),
        "assessment_changes": len(assessment_rows),
        "completeness": asdict(relevant),
    }
    if args.command == "resolve":
        message = (
            "Adopted the target set."
            if status in {OperationStatus.SUCCESS, OperationStatus.UNRESOLVED}
            else ""
        )
    elif args.command == "verify" and outcome.verifications:
        message = f"Verified {verified} of {len(outcome.verifications)} input(s)."
    elif outcome.materialization is not None:
        message = f"{_NAMES[args.command]} {placed} input(s). Received {_bytes(outcome.received_bytes)}."
    elif status is OperationStatus.SUCCESS:
        message = f"{_NAMES[args.command]} the selected inputs."
    else:
        message = "The operation did not complete."
    return Result(
        data,
        message,
        status,
        outcome.diagnostics,
        next_steps=steps,
        delta=ChangeDelta(old, current, delta_rows),
        items=(*rows, *({**row, "phase": "committed"} for row in delta_rows), *assessment_rows),
    )


def _pending(context, args):
    project = context.engine.load_project()
    if project.pending is None:
        return Result(
            {"pending_inputs": 0, "pending_id": None}, "No acquisition is pending."
        )
    pending = project.pending
    selected = select_input_ids(input_scope(args), pending)
    rows = tuple(
        {
            "logical_input_id": item.id,
            "path": item.path,
            "pinned": item.content is not None,
        }
        for item in pending.inputs
        if item.id in selected
    )
    pinned = sum(item["pinned"] for item in rows)
    return Result(
        {
            **_project_summary(project),
            "selected_inputs": len(rows),
            "selected_pinned": pinned,
        },
        f"{pinned} of {len(rows)} selected input(s) pinned.",
        OperationStatus.PARTIAL if pinned else OperationStatus.UNRESOLVED,
        next_steps=("mona resume",),
        items=rows,
    )


def _diff(context, args):
    snapshots = args.snapshots
    expected = args.expected_snapshot_id or (None,) * len(snapshots)
    if len(expected) != len(snapshots):
        raise error(ErrorCode.INVALID_ARGUMENT, "Supply an expected ID for each named Snapshot.")
    scope = input_scope(args)
    if len(snapshots) == 2:
        old, new = (explicit_snapshot(path, expected_id=identifier)
                    for path, identifier in zip(snapshots, expected, strict=True))
        request = DiffRequest(
            Comparison.SNAPSHOT_SNAPSHOT, scope, snapshot=old, other_snapshot=new
        )
        before, after = (
            {"snapshot_id": old.snapshot_id},
            {"snapshot_id": new.snapshot_id},
        )
    elif not snapshots:
        project = context.engine.load_project()
        request = DiffRequest(
            Comparison.INTENT_SNAPSHOT,
            scope,
            intent=project.intent,
            snapshot=project.snapshot,
        )
        before = (
            {"snapshot_id": project.snapshot.snapshot_id} if project.snapshot else None
        )
        after = (
            {"intent_fingerprint": project.intent.fingerprint}
            if project.intent
            else None
        )
    elif len(snapshots) == 1:
        snapshot = explicit_snapshot(snapshots[0], expected_id=expected[0])
        target = absolute(args.target) if args.target else context.root
        workspace = context.storage.workspace.inspect(
            ProjectFiles(target), snapshot, verify=False
        )
        request = DiffRequest(
            Comparison.SNAPSHOT_WORKSPACE, scope, snapshot=snapshot, workspace=workspace
        )
        before, after = (
            {"snapshot_id": snapshot.snapshot_id},
            {"workspace_snapshot_id": workspace.snapshot_id},
        )
    else:
        raise error(
            ErrorCode.INVALID_ARGUMENT, "Specify up to two Snapshots to compare."
        )
    changes = context.engine.diff(request)
    rows = _change_rows((changes,))
    status = _report_status(changes.diagnostics)
    return Result(
        {
            "comparison": changes.comparison.value,
            "changes": len(rows),
            "counts": dict(Counter(row["kind"] for row in rows)),
        },
        f"Found {len(rows)} change(s).",
        status,
        changes.diagnostics,
        delta=ChangeDelta(before, after, rows),
        items=rows,
        show_items=True,
    )


def _upstream(context, args):
    if args.approval is not None or args.target or args.method or args.exact:
        raise error(
            ErrorCode.INVALID_ARGUMENT,
            "Upstream inspection accepts selectors and network policy.",
        )
    snapshot = explicit_snapshot(args.snapshot, expected_id=args.expected_snapshot_id)
    report = context.engine.upstream(
        snapshot=snapshot, scope=input_scope(args), policy=context.policy(args)
    )
    changes = _change_rows((report.changes,))
    rows = tuple(
        {
            "provider": item.source.provider,
            "accession": item.source.accession,
            "distribution": item.source.distribution,
            "member": item.source.member,
            "status": item.status.value,
        }
        for item in report.observations
    )
    diagnostics = tuple(
        dict.fromkeys(
            (
                *report.changes.diagnostics,
                *(diag for item in report.observations for diag in item.diagnostics),
                *(diag for item in report.catalogues for diag in item.diagnostics),
            )
        )
    )
    unknown = any(row["status"] == "unknown" for row in rows)
    status = _report_status(
        diagnostics,
        unknown=unknown,
        progress=unknown and any(row["status"] != "unknown" for row in rows),
    )
    return Result(
        {
            "sources": len(rows),
            "changes": len(changes),
        },
        f"Inspected {len(rows)} Source(s). Found {len(changes)} change(s).",
        status,
        diagnostics,
        delta=ChangeDelta(changes=changes),
        items=(*rows, *changes),
    )


def _repair(context, args):
    snapshot, change, source = context.engine.repair(
        scope=InputScope(False, (input_selector(args.input),)), backup=args.backup,
        source=absolute(args.source) if args.source else None, dry_run=args.dry_run, policy=context.policy(args),
    )
    return Result(
        {
            "snapshot_id": snapshot.snapshot_id, "logical_input_id": change.logical_input_id,
            "path": change.path, "backup": args.backup, "source": str(source),
            "expected": change.expected.to_dict(), "measured": change.measured.to_dict(),
            "expected_additional_bytes": change.expected.size, "received_bytes": 0, "applied": not args.dry_run,
        },
        f"Repair will copy {_bytes(change.expected.size)} and save the changed file at {args.backup}."
        if args.dry_run else f"Restored {change.path} and saved the changed file at {args.backup}.",
    )


def _release(context, args):
    requested = input_scope(args, extra=args.inputs)
    if requested.all_inputs and not args.dry_run:
        raise error(
            ErrorCode.INVALID_ARGUMENT,
            "Specify the inputs to release. Use --dry-run to review all placements.",
        )
    step = context.engine.release(scope=requested, dry_run=args.dry_run)
    if isinstance(step, ReleasePlan):
        releasable = set(step.releasable)
        rows = tuple(
            {"logical_input_id": item, "releasable": item in releasable}
            for item in step.logical_input_ids
        )
        return Result(
            {
                "releasable": len(releasable),
                "requested": len(rows),
                "snapshot_id": step.snapshot_id,
            },
            f"{len(releasable)} of {len(rows)} placement(s) can be released.",
            _report_status(step.diagnostics, progress=bool(releasable)),
            step.diagnostics,
            items=rows,
            show_items=True,
        )
    rows = tuple(
        {"logical_input_id": item.input_id, "path": item.path}
        for item in step.entries
        if item.released
    )
    return Result(
        {"released_inputs": len(rows), "snapshot_id": step.snapshot_id},
        f"The workspace has {len(rows)} released placement(s).",
        items=rows,
    )


def run(context, args):
    if (
        args.command in {"plan", "status"}
        or getattr(args, "dry_run", False)
        and args.command in {"sync", "update", "resume"}
    ):
        return _plan(context, args)
    if args.command in _NAMES:
        return _result(context, args)
    return {
        "pending": _pending,
        "diff": _diff,
        "snapshot-compare": _diff,
        "upstream": _upstream,
        "release": _release,
        "repair": _repair,
    }[args.command](context, args)
