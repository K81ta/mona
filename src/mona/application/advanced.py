"""Application operations for adopting, sharing, and verifying pinned definitions."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import replace
from pathlib import Path

from mona.contracts.cli import ChangeDelta, OperationStatus
from mona.contracts.common import ProjectFiles, WritePurpose, WriteScope
from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError
from mona.contracts.resolution import (
    ChangeKind,
    ImportRequest,
    PublicationRequest,
    PublicVerificationRequest,
    SnapshotOrigin,
    SnapshotReference,
    SourceRebinding,
    SourceRestorationStatus,
    ThreeWayDisposition,
)
from mona.contracts.sources import AdoptionDisposition, AdoptionFormat, AdoptionInput
from mona.contracts.storage import ProjectMutation, RegistrationRequest, Visibility
from mona.core.canonical import ValidationError, atomic_write, loads, placement_path
from mona.core.intent import Intent
from mona.core.models import Source
from mona.core.snapshot import Snapshot, write_snapshot
from mona.resolution.pending import load_project
from mona.resolution.sharing import SnapshotImporterService
from mona.resolution.three_way import ThreeWayDiffService
from mona.resolution.verification import (
    dumps_public_verification,
    public_verification_dict,
)
from mona.sources.adoption import GenericAdoptionEngine

from .context import absolute, explicit_snapshot
from .result import Result, error
from .scopes import input_scope

_ADOPTION_FORMATS = {
    "files": AdoptionFormat.FILES,
    "csv": AdoptionFormat.DELIMITED,
    "tsv": AdoptionFormat.DELIMITED,
    "checksums": AdoptionFormat.CHECKSUM_LIST,
    "fetchngs-1": AdoptionFormat.FETCHNGS_1,
    "fetchngs-2": AdoptionFormat.FETCHNGS_2,
}


def _assignment(value: str, label: str) -> tuple[str, str]:
    key, separator, rhs = value.partition("=")
    if not separator or not key or not rhs:
        raise error(ErrorCode.INVALID_ARGUMENT, f"Expected NAME=VALUE for {label}.")
    return key, rhs


def _source(value: str) -> Source:
    if value.startswith("{"):
        return Source.from_dict(loads(value))
    return Source("url", url=value)


def _snapshot_delta(before, after, changes=()) -> ChangeDelta:
    def summary(snapshot):
        if snapshot is None:
            return None
        return {"snapshot_id": snapshot.snapshot_id, "dataset_id": snapshot.dataset_id, "input_count": len(snapshot.inputs)}

    return ChangeDelta(summary(before), summary(after), tuple(changes))


def _apply_adoption(context, output, engine, plan, policy, *, files: ProjectFiles, prefix: str | None):
    root = files.root
    destination = absolute(output) if output is not None else None
    if destination == root / files.snapshot:
        destination = None
    if destination is not None:
        _require_new_snapshot(destination)
    target = load_project(files, context.transactions)
    if target.pending is not None:
        raise error(ErrorCode.PENDING_CONFLICT, "Finish the adopted resolution before adopting other files.")
    if target.intent is not None and (
        (target.snapshot is not None and target.intent.fingerprint != target.snapshot.intent_fingerprint)
        or (target.snapshot is None and target.intent != Intent())
    ):
        raise error(ErrorCode.PROJECT_CHANGED, "Resolve the existing Intent changes before adoption.")
    adopted = engine.adopt(plan, policy=policy, placement_prefix=prefix)
    intent = target.intent or Intent(())
    existing = {row.key: row for row in intent.requests}
    for request in engine.intent(plan, placement_prefix=prefix).requests:
        if request.key in existing and existing[request.key] != request:
            raise error(ErrorCode.PROJECT_CHANGED, "An adopted path has a different existing request.")
        intent = intent.with_request(request)
    current = target.snapshot
    if current is None:
        snapshot = replace(adopted, intent_fingerprint=intent.fingerprint)
    else:
        inputs = {row.id: row for row in current.inputs}
        requests = {row.key: row for row in current.requests}
        for row in adopted.inputs:
            if row.id in inputs and inputs[row.id] != row:
                raise error(ErrorCode.PATH_CONFLICT, "An adopted path has different existing Content.")
            inputs[row.id] = row
        requests.update({row.key: row for row in adopted.requests})
        snapshot = replace(current, inputs=tuple(inputs.values()), requests=tuple(requests.values()),
                           intent_fingerprint=intent.fingerprint)
    if current != snapshot:
        scopes = (WriteScope(root, (files.intent, files.snapshot), purpose=WritePurpose.PROJECT_METADATA),)
        with context.transactions.begin(files, expected=target.revision, write_scopes=scopes) as session:
            session.stage(ProjectMutation(intent=intent, snapshot=snapshot))
            session.commit()
    issues = []
    try:
        inventory = engine.inventory(plan, placement_prefix=prefix)
        context.storage.register(RegistrationRequest(root, inventory, Visibility.PROJECT_PRIVATE))
    except OperationError as exc:
        issues.append(exc.diagnostic)
    except OSError:
        issues.append(Diagnostic(ErrorCode.IO_ERROR, "Could not index the adopted files."))
    if destination is not None:
        try:
            write_snapshot(destination, snapshot)
        except FileExistsError:
            issues.append(Diagnostic(ErrorCode.PATH_CONFLICT, "The named Snapshot output became occupied."))
        except OSError:
            issues.append(Diagnostic(ErrorCode.IO_ERROR, "Could not write the named Snapshot output."))
    return current, snapshot, tuple(issues)


def _adopt(context, args) -> Result:
    root = absolute(args.path)
    if args.project is not None and not root.is_relative_to(context.root):
        raise error(ErrorCode.INVALID_PATH, "Adopt a file or directory inside the explicitly selected project.")
    if root.is_file():
        root, files = root.parent, (Path(root.name),)
    else:
        files = ()
    project_files = context.files if args.project is not None else ProjectFiles(root)
    prefix = placement_path(root.relative_to(project_files.root).as_posix()) if root != project_files.root else None
    metadata = tuple(absolute(value) if absolute(value).is_relative_to(root) else Path(value) for value in args.metadata)
    engine = GenericAdoptionEngine(context.registry, allow_url_metadata=args.allow_url_metadata)
    format = _ADOPTION_FORMATS.get(args.format)
    request = AdoptionInput(root, files, metadata, format, tuple(_assignment(value, "--column") for value in args.column))
    if args.format == "fetchngs":
        formats = [value for value in engine.probe(request) if value in {AdoptionFormat.FETCHNGS_1, AdoptionFormat.FETCHNGS_2}]
        if len(formats) != 1:
            raise error(ErrorCode.SOURCE_AMBIGUOUS, "Specify the fetchngs output generation explicitly.")
        request = replace(request, format=formats[0])
    policy = context.policy(args)
    plan = engine.plan(request, policy=policy)
    project_paths = {f"{prefix}/{row.entry.path}": row.entry.path for row in plan.matches} if prefix is not None else {}
    local_choices = tuple(project_paths.get(path, path) for path in args.as_local)
    plan = engine.choose_local(plan, paths=local_choices)
    for raw in args.as_public:
        selected_path, separator, proposed = raw.partition("=")
        path = project_paths.get(selected_path, selected_path)
        row = next((row for row in plan.matches if row.entry.path == path), None)
        if row is None:
            raise error(ErrorCode.TARGET_NOT_FOUND, "No adoption row matches the requested path.")
        if path in local_choices:
            raise error(ErrorCode.INVALID_ARGUMENT, "A path has both local and public adoption choices.")
        if separator:
            source = _source(proposed)
        elif row.source is not None and row.disposition is AdoptionDisposition.PUBLIC:
            source = row.source
        elif len(row.entry.possible_sources) == 1:
            source = row.entry.possible_sources[0]
        else:
            raise error(ErrorCode.SOURCE_AMBIGUOUS, "Specify PATH=SOURCE_JSON to choose among public distributions.")
        plan = engine.choose_public(plan, path=path, source=source, policy=policy)
    counts = Counter(row.disposition.value for row in plan.matches)
    inventory = engine.inventory(plan, placement_prefix=prefix)
    data = {"format": plan.request.format.value, "counts": dict(counts), "inventory_id": inventory.inventory_id,
            "input_count": len(plan.matches), "download_bytes": 0}
    items = tuple({
        "path": f"{prefix}/{row.entry.path}" if prefix is not None else row.entry.path,
        "relation": row.entry.relation.value, "disposition": row.disposition.value,
        "content": row.content.to_dict() if row.content is not None else None,
        "source": row.source.to_dict() if row.source is not None else None,
        "possible_sources": [source.to_dict() for source in row.entry.possible_sources],
        "diagnostics": [diagnostic.to_dict() for diagnostic in row.diagnostics],
    } for row in plan.matches)
    if counts[AdoptionDisposition.UNRESOLVED.value]:
        return Result(data, "Adoption has unresolved files.", OperationStatus.UNRESOLVED, plan.diagnostics, items=items)
    if not args.apply:
        return Result(data, "Reviewed existing files without downloading data.", diagnostics=plan.diagnostics,
                      items=items, next_steps=("Repeat with --apply to adopt these files.",))
    before, after, issues = _apply_adoption(
        context, args.snapshot, engine, plan, policy, files=project_files, prefix=prefix,
    )
    data.update(snapshot_id=after.snapshot_id, dataset_id=after.dataset_id)
    return Result(data, "Adopted the existing files in place.",
                  OperationStatus.PARTIAL if issues else OperationStatus.SUCCESS, plan.diagnostics + issues,
                  delta=_snapshot_delta(before, after), items=items)


def _reference(args) -> SnapshotReference:
    if args.git is not None or args.git_path is not None:
        repository = args.snapshot if "://" in args.snapshot else str(absolute(args.snapshot))
        return SnapshotReference(SnapshotOrigin.GIT, args.git_path or "inputs.mona.json",
                                 repository, args.git, expected_id=args.expected_snapshot_id)
    return SnapshotReference(SnapshotOrigin.LOCAL, str(absolute(args.snapshot)), expected_id=args.expected_snapshot_id)


def _change(change) -> dict:
    return {"kind": change.kind.value, "field": change.field,
            "logical_input_id": change.logical_input_id, "request_key": change.request_key,
            "before": {"known": change.before.known, "present": change.before.present, "value": change.before.value},
            "after": {"known": change.after.known, "present": change.after.present, "value": change.after.value}}


def _import(context, args) -> Result:
    if args.compare is not None or args.command == "compare-import":
        return _compare_import(context, args)
    if args.take_upstream or args.keep_local:
        raise error(ErrorCode.INVALID_ARGUMENT, "Field choices require an import comparison.")
    importer = SnapshotImporterService(context.transactions)
    policy = context.policy(args)
    reference = _reference(args)
    target = context.engine.load_project(recover=args.apply and not args.dry_run)
    request = ImportRequest(reference, target, input_scope(args), args.prefix)
    plan = importer.plan(request, policy=policy)
    if plan.definition is None:
        return Result({}, "Import conflicts with the target project.", OperationStatus.FAILED, plan.diagnostics)
    apply = args.apply and not args.dry_run
    after = importer.apply(plan).snapshot if apply else plan.definition
    data = {"source_snapshot_id": plan.source.snapshot.snapshot_id, "commit": plan.source.resolved_commit,
            "snapshot_id": after.snapshot_id, "dataset_id": after.dataset_id, "applied": apply,
            "reusable_destination_count": sum(row.kind is ChangeKind.REUSE for row in plan.changes)}
    rows = tuple(_change(row) for row in plan.changes)
    return Result(data, "Imported the selected definition." if apply else "Prepared an import preview.",
                  diagnostics=plan.diagnostics, items=rows, delta=_snapshot_delta(target.snapshot, after, rows))


def _compare_import(context, args) -> Result:
    if args.prefix is not None:
        raise error(ErrorCode.INVALID_ARGUMENT, "A comparison uses the placement recorded by the import.")
    after = target = context.engine.load_project(recover=args.apply and not args.dry_run)
    local = target.snapshot
    if local is None:
        raise error(ErrorCode.INVALID_SNAPSHOT, "Import comparison requires a local Snapshot.")
    if args.compare is not None:
        bases = tuple(record for record in local.imports if record.snapshot_id == args.compare)
        if len(bases) != 1:
            raise error(ErrorCode.IMPORT_BASE_MISSING, "The requested import base is missing or ambiguous.")
    else:
        bases = local.imports
        if len(bases) > 1:
            raise error(ErrorCode.IMPORT_CONFLICT, "Specify the imported Snapshot ID with --compare.")
    base = bases[0] if bases else None
    importer = SnapshotImporterService(context.transactions)
    definition = importer.load(_reference(args), policy=context.policy(args))
    upstream = definition.snapshot
    scope = input_scope(args)
    diff = ThreeWayDiffService()
    report = diff.compare(base, local, upstream)
    scoped = diff.scoped_rows(report, local, upstream, scope)
    indexed = {f"{row.target_input_id}#{row.field}": row for row in scoped}
    choices = set(args.take_upstream)
    if (len(choices) != len(args.take_upstream) or len(set(args.keep_local)) != len(args.keep_local)
            or choices.intersection(args.keep_local) or (choices | set(args.keep_local)) - indexed.keys()):
        raise error(ErrorCode.INVALID_ARGUMENT, "Choose one side per comparison key within the selected scope.")
    apply = args.apply and not args.dry_run and bool(choices)
    if apply:
        selected = tuple((indexed[key].target_input_id, indexed[key].field) for key in sorted(choices))
        after = importer.apply_comparison(target, report, base=base, upstream=upstream, selected=selected, scope=scope)
    counts = Counter(row.disposition.value for row in scoped)
    data = {"base_snapshot_id": report.base_snapshot_id, "upstream_snapshot_id": report.upstream_snapshot_id,
            "local_snapshot_id": report.local_snapshot_id, "counts": dict(counts), "applied": apply}
    rows = tuple({"key": key, "source_input_id": row.source_input_id, "target_input_id": row.target_input_id,
                  "field": row.field, "disposition": row.disposition.value,
                  "base_fingerprint": row.base_fingerprint,
                  "local": {"known": row.local.known, "present": row.local.present, "value": row.local.value},
                  "upstream": {"known": row.upstream.known, "present": row.upstream.present, "value": row.upstream.value}}
                 for key, row in indexed.items())
    diagnostics = report.diagnostics if any(row.disposition is ThreeWayDisposition.BASE_MISSING for row in scoped) else ()
    status = OperationStatus.PARTIAL if diagnostics else OperationStatus.SUCCESS
    return Result(data, "Compared imported and local definitions.", status, diagnostics,
                  delta=_snapshot_delta(local, after.snapshot) if apply else None, items=rows)


def _snapshot(context, args) -> Snapshot:
    snapshot = explicit_snapshot(args.snapshot, expected_id=args.expected_snapshot_id)
    if snapshot is None:
        snapshot = context.engine.load_project().snapshot
    if snapshot is None:
        raise error(ErrorCode.TARGET_NOT_FOUND, "The project has no complete Snapshot.")
    return snapshot


def _restoration_row(row) -> dict:
    return {"logical_input_id": row.logical_input_id, "source": row.source.to_dict(),
            "status": row.status.value, "received_bytes": row.received_bytes,
            "expected": row.expected.to_dict(), "observed": row.observed.to_dict() if row.observed else None,
            "diagnostics": [diagnostic.to_dict() for diagnostic in row.diagnostics]}


def _require_new_snapshot(path: Path) -> None:
    if not path.name.endswith(".mona.json") or path.name == "mona.pending.json":
        raise error(ErrorCode.INVALID_PATH, "A named Snapshot requires a .mona.json output path.")
    if path.is_symlink() or path.exists():
        raise error(ErrorCode.PATH_CONFLICT, "A named Snapshot requires a new output path.")
    if not path.parent.is_dir():
        raise error(ErrorCode.TARGET_NOT_FOUND, "The Snapshot output directory does not exist.")


def _publish(context, args) -> Result:
    snapshot = _snapshot(context, args)
    rebindings = defaultdict(list)
    ids = {item.path: item.id for item in snapshot.inputs}
    for assignment in args.rebind:
        target, location = _assignment(assignment, "--rebind")
        rebindings[ids.get(target, target)].append(_source(location))
    bindings = tuple(SourceRebinding(key, tuple(sources)) for key, sources in sorted(rebindings.items()))
    request = PublicationRequest(snapshot, bindings, input_scope(args), tuple(args.redact))
    policy = context.policy(args)
    publisher = context.engine.public_verifier.publisher()
    plan = publisher.plan(request, policy=policy)
    proposed = publisher.preview(plan)
    rows = publisher.verification_targets(plan)
    data = {"snapshot_id": snapshot.snapshot_id, "expected_download_bytes": plan.expected_download_bytes,
            "proposed_snapshot_id": proposed.snapshot_id if proposed else None, "applied": False,
            "proposed_rebinding_source_count": len(rows), "verified_rebinding_source_count": 0,
            "verification_scope": "none"}
    if not args.apply or args.dry_run:
        return Result(data, "Prepared a publication preview.",
                      OperationStatus.FAILED if plan.diagnostics else OperationStatus.SUCCESS,
                      plan.diagnostics, items=tuple(_restoration_row(row) for row in rows),
                      delta=_snapshot_delta(snapshot, proposed, (_change(row) for row in plan.changes)))
    if args.output is None:
        raise error(ErrorCode.INVALID_ARGUMENT, "Publication requires --output for the new Snapshot.")
    path = absolute(args.output)
    _require_new_snapshot(path)
    result = publisher.publish(plan, policy=policy)
    verified = tuple(row for row in result.sources if row.status is SourceRestorationStatus.VERIFIED)
    data.update(verified_rebinding_source_count=len(verified), received_bytes=sum(row.received_bytes for row in result.sources))
    if verified:
        data["verification_scope"] = "rebindings"
    if result.snapshot is None:
        return Result(data, "Could not write the publication Snapshot.", OperationStatus.FAILED, result.diagnostics,
                      items=tuple(_restoration_row(row) for row in result.sources))
    write_snapshot(path, result.snapshot)
    data.update(applied=True, published_snapshot_id=result.snapshot.snapshot_id)
    message = "Wrote the publication Snapshot."
    if verified:
        covered = {row.logical_input_id for row in verified}
        if covered == {item.id for item in result.snapshot.inputs}:
            data["verification_scope"] = "full_output"
            message = f"Wrote the publication Snapshot after verifying all {len(verified)} rebound Sources."
        else:
            message = f"Wrote the publication Snapshot after verifying {len(verified)} rebound Sources."
    return Result(data, message, diagnostics=result.diagnostics,
                  items=tuple(_restoration_row(row) for row in result.sources),
                  delta=_snapshot_delta(snapshot, result.snapshot, (_change(row) for row in plan.changes)))


def _verify_public(context, args) -> Result:
    snapshot = _snapshot(context, args)
    policy = context.policy(args)
    request = PublicVerificationRequest(snapshot, input_scope(args), policy.max_download_bytes)
    verifier = context.engine.public_verifier.for_execution(policy=policy, staging_parent=None)
    plan = verifier.plan(request)
    data = {"snapshot_id": snapshot.snapshot_id, "dataset_id": snapshot.dataset_id,
            "expected_download_bytes": plan.expected_download_bytes}
    if args.dry_run:
        return Result(data, "Estimated independent public restoration.",
                      OperationStatus.FAILED if plan.diagnostics else OperationStatus.SUCCESS,
                      plan.diagnostics, items=tuple(_restoration_row(row) for row in plan.targets))
    report = verifier.verify(plan)
    if args.output is not None:
        atomic_write(absolute(args.output), dumps_public_verification(report))
    wire = public_verification_dict(report)
    del wire["diagnostics"]
    sources = wire.pop("sources")
    contents = wire.pop("contents")
    failed, unresolved = wire.pop("failed_inputs"), wire.pop("unresolved_inputs")
    data.update(
        wire, source_count=len(sources), content_count=len(contents),
        failed_input_count=len(failed), unresolved_input_count=len(unresolved),
    )
    status = OperationStatus.SUCCESS if report.publicly_restored else (
        OperationStatus.UNKNOWN if report.publicly_restored is None else OperationStatus.FAILED
    )
    items = (
        tuple(dict(row, kind="source") for row in sources)
        + tuple(dict(row, kind="content") for row in contents)
        + tuple({"kind": "failed_input", "logical_input_id": input_id} for input_id in failed)
        + tuple({"kind": "unresolved_input", "logical_input_id": input_id} for input_id in unresolved)
    )
    message = "Verified independent public restoration." if report.publicly_restored else "Public restoration remains incomplete."
    return Result(data, message, status, report.diagnostics, items=items)


def run(context, args) -> Result:
    handlers = {"adopt": _adopt, "import": _import, "compare-import": _import, "publish": _publish,
                "verify-public": _verify_public}
    try:
        return handlers[args.command](context, args)
    except ValidationError:
        raise error(ErrorCode.INVALID_ARGUMENT, "The supplied definition, scope, or output path is invalid.") from None
