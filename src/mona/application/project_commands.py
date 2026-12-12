"""Intent authoring, scoped relationships and analysis artifacts."""

from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path
from urllib.parse import unquote, urlsplit

from mona.contracts.cli import ChangeDelta, OperationStatus
from mona.contracts.common import ProjectFiles, WritePurpose, WriteScope
from mona.contracts.diagnostics import ErrorCode
from mona.contracts.sources import Distribution, ResolutionStatus
from mona.contracts.storage import (
    LocatedContent,
    LookupStatus,
    ProjectMutation,
    StorageTier,
    StoreQuery,
)
from mona.core.binding import validate_forest
from mona.core.canonical import ValidationError, atomic_write, digest
from mona.core.intent import Intent, IntentBinding, IntentChild, Request
from mona.core.models import LogicalInput, Source
from mona.core.snapshot import Snapshot, write_snapshot
from mona.core.state import Availability, PlacementMethod, Verification
from mona.resolution.capture import AnalysisCapture
from mona.resolution.export import IncompleteListingError, normalize_listing
from mona.resolution.pending import load_project, validate_pending
from mona.resolution.scope import select_input_ids
from mona.resolution.selection import SelectionManager, select_snapshot
from mona.sources.common import canonical_provider_name
from mona.sources.correspondence import SequencingReadRelation
from mona.storage.lifecycle import remove_requests

from .context import absolute, explicit_snapshot
from .result import Result, error
from .scopes import input_scope, input_selector

_READS = re.compile(
    r"(?:[SED][RPSX][RPSX]|PRJ(?:NA|EB|DB)|SAM(?:N|EA|D)|GS[EM])\d+", re.IGNORECASE
)
_ASSEMBLY = re.compile(r"GC[AF]_\d+(?:\.\d+)?", re.IGNORECASE)
_PROVIDER = re.compile(r"[a-z][a-z0-9_-]*")
_READ_PROVIDERS = {"ena", "ncbi", "geo"}
_ZENODO_DOI = re.compile(r"(?:https://doi\.org/)?10\.5281/zenodo\.\d+", re.IGNORECASE)


def _request(args, source: str) -> Request:
    options = {
        name: getattr(args, name, None)
        for name in ("distribution", "release", "assembly", "placement", "output")
    }
    options.update(
        {
            target: tuple(getattr(args, source_attr))
            for target, source_attr in (
                ("members", "member"),
                ("runs", "run"),
                ("samples", "sample"),
                ("include", "include"),
                ("exclude", "exclude"),
            )
        }
    )
    options["expected_checksums"] = {
        algorithm: value
        for algorithm in ("sha256", "md5")
        if (value := getattr(args, algorithm, None)) is not None
    }
    provider = args.provider
    prefix, sep, value = source.partition(":")
    if (
        sep
        and _PROVIDER.fullmatch(prefix)
        and not source.lower().startswith(("https://", "http://", "ftp://"))
    ):
        named = canonical_provider_name(prefix)
        override = canonical_provider_name(provider) if provider is not None else named
        if named == "reads" and override in _READ_PROVIDERS:
            named = override
        elif named != override and (override != "reads" or named not in _READ_PROVIDERS):
            raise error(
                ErrorCode.INVALID_ARGUMENT, "The source prefix and --provider disagree."
            )
        provider, source = named, value
    if provider is None:
        if _ZENODO_DOI.fullmatch(source):
            provider = "zenodo"
        elif source.lower().startswith(("https://", "http://", "ftp://")):
            provider = "url"
        elif _ASSEMBLY.fullmatch(source):
            provider = "ncbi_refseq" if source.upper().startswith("GCF") else "ncbi_genbank"
            source = source.upper()
        elif _READS.fullmatch(source):
            provider, source = "reads", source.upper()
        elif "/" in source or "." in source:
            provider = "local"
        else:
            raise error(
                ErrorCode.INVALID_ARGUMENT, "Specify an accession, URL, or local:PATH."
            )
    provider = canonical_provider_name(provider)
    if provider == "url":
        options["url"] = source
        key_hint = unquote(urlsplit(source).path.rsplit("/", 1)[-1])
    elif provider == "local":
        options["path"] = source.removeprefix("./")
        key_hint = Path(source).name
    elif provider == "gencode" and re.fullmatch(
        r"v?(?:M)?\d+(?:lift37)?", source, re.IGNORECASE
    ):
        options["release"] = options["release"] or source
        key_hint = f"gencode-{source}"
    else:
        if provider in _READ_PROVIDERS | {"reads"} and _READS.fullmatch(source):
            source = source.upper()
        options["accession"] = source
        key_hint = source
    key = getattr(args, "key", None)
    if key is None:
        key = re.sub(r"[^A-Za-z0-9_.-]+", "-", key_hint).strip(".-_") or provider
    return Request(key, provider, **options)


def _project(context):
    if not context.root.is_dir():
        raise error(ErrorCode.TARGET_NOT_FOUND, "The project directory does not exist.")
    return load_project(context.files, context.transactions)


def _intent(project) -> Intent:
    if project.intent is None:
        raise error(
            ErrorCode.INVALID_INTENT, "There is no project Intent. Run mona init."
        )
    return project.intent


def _write(context, project, mutation) -> None:
    paths = tuple(
        name
        for selected, name in (
            (mutation.intent, context.files.intent),
            (mutation.snapshot, context.files.snapshot),
            (mutation.pending, context.files.pending),
        )
        if selected is not None
    )
    scope = WriteScope(context.root, paths, purpose=WritePurpose.PROJECT_METADATA)
    with context.transactions.begin(
        context.files, expected=project.revision, write_scopes=(scope,)
    ) as session:
        session.stage(mutation)
        session.commit()


def _intent_info(intent):
    if intent is None:
        return None
    return {
        "requests": len(intent.requests),
        "selections": len(intent.selections),
        "bindings": len(intent.bindings),
        "intent_fingerprint": intent.fingerprint,
    }


def _intent_result(before, after, message, *, actions=(), dry_run=False, next_steps=()):
    return Result(
        {**_intent_info(after), "dry_run": dry_run},
        message,
        next_steps=next_steps,
        delta=ChangeDelta(
            _intent_info(before), _intent_info(after), tuple(actions)
        ),
        items=tuple(actions),
        show_items=bool(actions and dry_run),
    )


def _init(context, args):
    context.root.mkdir(parents=True, exist_ok=True)
    project = _project(context)
    existing = project.intent
    if existing is None:
        initial = Intent()
        _write(context, project, ProjectMutation(intent=initial))
        message = "Created mona.toml."
    else:
        initial = existing
        message = "mona.toml already exists."
    return _intent_result(
        existing, initial, message, next_steps=("mona add ACCESSION",)
    )


def _edit(context, args):
    project = _project(context)
    before = after = _intent(project)
    if project.pending is not None:
        raise error(
            ErrorCode.PENDING_CONFLICT,
            "Finish the adopted target set with mona resume before editing requests.",
        )
    if args.command == "add":
        if len(args.sources) != 1 and (args.key or args.output):
            raise error(
                ErrorCode.INVALID_ARGUMENT, "--key and --output require one source."
            )
        declarations = tuple(_request(args, source) for source in args.sources)
        occupied = {request.key for request in before.requests}
        for request in declarations:
            context.registry.get(request.provider)
            if request.key in occupied:
                raise error(
                    ErrorCode.PATH_CONFLICT,
                    "A request with this key already exists. Choose --key.",
                )
            occupied.add(request.key)
            after = after.with_request(request)
        keys = tuple(item.key for item in declarations)
        action = "add"
        message = (
            "Preview of requested additions."
            if args.dry_run
            else f"Declared {len(keys)} request(s)."
        )
    else:
        keys = tuple(dict.fromkeys(args.keys))
        if not set(keys) <= {request.key for request in before.requests}:
            raise error(
                ErrorCode.TARGET_NOT_FOUND,
                "An explicit request key was not found. No requests were removed.",
            )
        try:
            after = remove_requests(before, keys)
        except ValidationError:
            raise error(
                ErrorCode.INVALID_INTENT,
                "Remove the request references from Selections and Bindings first.",
            ) from None
        action = "remove"
        message = (
            "Preview of requested removals."
            if args.dry_run
            else f"Removed {len(keys)} request(s) from Intent."
        )
    if not args.dry_run and after != before:
        _write(context, project, ProjectMutation(intent=after))
    return _intent_result(
        before,
        after,
        message,
        actions=tuple({"action": action, "request_key": key} for key in keys),
        dry_run=args.dry_run,
        next_steps=("mona sync",),
    )


def _distribution_row(item: Distribution, *, detailed: bool) -> dict:
    source = item.source
    evidence = item.evidence
    row = {
        "provider": source.provider, "accession": source.accession, "distribution": source.distribution,
        "member": source.member, "suggested_path": item.suggested_path, "size": evidence.size,
        "checksums": dict(source.checksums),
    }
    if not detailed:
        return row
    row.update(
        metadata=dict(source.metadata), geo_samples=list(source.geo_samples),
        geo_series_accessions=list(source.geo_series_accessions),
        evidence={
            "checksums": [{"algorithm": proof.algorithm, "checksum": proof.checksum, "basis": proof.basis.value}
                          for proof in evidence.checksums],
            "bsd_checksum": evidence.bsd_checksum.to_dict() if evidence.bsd_checksum is not None else None,
            "immutable_version": evidence.immutable_version,
            "current_version_confirmed": evidence.current_version_confirmed,
        },
    )
    reads = item.reads
    if reads is not None:
        row.update(read_role=reads.role.value, read_role_basis=reads.basis.value, pair_key=reads.pair_key,
                   library_layout="unknown", pair_basis=None)
        if isinstance(reads, SequencingReadRelation):
            row.update(library_layout=reads.library_layout.value,
                       pair_basis=reads.pair_basis.value if reads.pair_basis is not None else None)
    return row


def _search(context, args):
    request = _request(args, args.source)
    selected = context.registry.get(request.provider).resolve(
        request, policy=context.policy(args)
    )
    statuses = {
        ResolutionStatus.COMPLETE: OperationStatus.SUCCESS,
        ResolutionStatus.PARTIAL: OperationStatus.PARTIAL,
        ResolutionStatus.UNAVAILABLE: OperationStatus.FAILED,
        ResolutionStatus.UNKNOWN: OperationStatus.UNKNOWN,
    }
    detailed = bool(args.details or args.limit is not None or args.cursor or args.save_report)
    rows = tuple(_distribution_row(item, detailed=detailed) for item in selected.distributions)
    status = statuses[selected.status]
    diagnostics = selected.diagnostics
    if status is OperationStatus.FAILED and not any(
        item.severity.value == "error" for item in diagnostics
    ):
        diagnostics += (
            error(
                ErrorCode.SOURCE_UNAVAILABLE,
                "The archive did not return any distributions.",
            ).diagnostic,
        )
    return Result(
        {"distributions": len(rows), "request_key": request.key},
        f"Found {len(rows)} distribution(s).",
        status,
        diagnostics,
        items=rows,
        show_items=True,
    )


def _definition(project):
    return (project.pending or project.snapshot) if project is not None else None


def _require_definition(project):
    value = _definition(project)
    if value is None:
        raise error(
            ErrorCode.RESOLUTION_INCOMPLETE,
            "There is no adopted definition. Run mona sync or mona resolve.",
        )
    return value


def member_refs(project, values, *, binding=False, remove=False):
    intent = _intent(project)
    keys = {item.key for item in intent.requests}
    known_bindings = {item.id for item in intent.bindings}
    definition = _definition(project)
    result = []
    for value in values:
        if value.startswith("request:") or (binding and value in known_bindings):
            result.append(value)
        elif value in keys:
            result.append(f"request:{value}")
        elif definition is not None:
            from mona.contracts.common import InputScope

            references = sorted(
                select_input_ids(
                    InputScope(False, (input_selector(value),)), definition
                )
            )
            if not references or (binding and len(references) != 1):
                raise error(
                    ErrorCode.TARGET_NOT_FOUND,
                    "This reference must select an individual input.",
                )
            result.extend(references)
        elif not remove and value.startswith("mona.logical-input/1:sha256:"):
            result.append(value)
        else:
            raise error(
                ErrorCode.TARGET_NOT_FOUND,
                "This reference has no matching request or adopted input.",
            )
    return tuple(dict.fromkeys(result))


def _selection(context, args):
    project = _project(context)
    dry_run = getattr(args, "dry_run", False)
    manager = SelectionManager(context.transactions, preview=dry_run)
    if args.action in {"show", "list"}:
        selections = (
            (manager.get(project, args.name),)
            if args.action == "show"
            else manager.list(project)
        )
        rows = tuple(item.to_dict() for item in selections)
        return Result(
            {"selections": len(rows)},
            f"{len(rows)} Selection(s).",
            items=rows,
            show_items=True,
        )
    before = _intent(project)
    if args.action == "delete":
        after = manager.delete(project, args.name)
    elif args.action == "rename":
        after = manager.rename(project, args.name, args.new_name)
    else:
        command = {
            "create": manager.create,
            "set": manager.replace_members,
            "add": manager.add_members,
            "remove": manager.remove_members,
        }[args.action]
        after = command(
            project,
            args.name,
            member_refs(project, args.members, remove=args.action == "remove"),
        )
    return _intent_result(
        before,
        _intent(after),
        "Preview of Selection edit." if dry_run else "Updated Selection.",
        dry_run=dry_run,
        actions=({"action": args.action, "name": args.name},),
    )


def _binding(context, args):
    project = _project(context)
    before = _intent(project)
    by_id = {item.id: item for item in before.bindings}
    if args.action in {"list", "show"}:
        resolved = {
            item.id: item for item in getattr(_definition(project), "bindings", ())
        }
        if args.action == "show" and args.name not in by_id.keys() | resolved.keys():
            raise error(ErrorCode.TARGET_NOT_FOUND, "The Binding was not found.")
        keys = (
            [args.name]
            if args.action == "show"
            else sorted(by_id.keys() | resolved.keys())
        )
        rows = tuple(
            {
                "id": key,
                "intent": by_id[key].to_dict() if key in by_id else None,
                "resolved": resolved[key].to_dict() if key in resolved else None,
            }
            for key in keys
        )
        return Result(
            {"bindings": len(rows)},
            f"{len(rows)} Binding(s).",
            items=rows,
            show_items=True,
        )
    dry_run = getattr(args, "dry_run", False)
    try:
        if args.action == "delete":
            if args.name not in by_id:
                raise error(
                    ErrorCode.TARGET_NOT_FOUND, "The Binding is not declared in Intent."
                )
            if any(
                child.ref == args.name
                for item in by_id.values()
                for child in item.children
            ):
                raise error(
                    ErrorCode.INVALID_BINDING,
                    "Remove parent Binding references before deleting this Binding.",
                )
            after = before.without_bindings((args.name,))
        else:
            children = []
            for entry in args.children:
                role, sep, member = entry.partition("=")
                if not sep or not member:
                    raise ValidationError("Invalid Binding operand")
                (ref,) = member_refs(project, (member,), binding=True)
                children.append(IntentChild(role, ref))
            after = before.with_binding(
                IntentBinding(
                    args.name, args.kind, tuple(children), args.sample_key, args.label
                )
            )
        pending = _binding_pending(project, before, after)
    except ValidationError:
        raise error(
            ErrorCode.INVALID_BINDING,
            "The Binding kind, roles, or member relationships are invalid.",
        ) from None
    if pending is not None:
        after = after.with_pending(pending.pending_id, pending.record_id)
        validate_pending(replace(project, intent=after, pending=pending))
    if not dry_run and before != after:
        _write(context, project, ProjectMutation(intent=after, pending=pending))
    return _intent_result(
        before,
        after,
        "Preview of Binding edit." if dry_run else "Updated Binding.",
        dry_run=dry_run,
        actions=({"action": args.action, "id": args.name},),
    )


def _validate_draft_forest(intent):
    names = {item.id for item in intent.bindings}
    leaves = {
        child.ref
        for item in intent.bindings
        for child in item.children
        if child.ref not in names
    }
    ids = {
        ref: f"mona.logical-input/1:sha256:{digest('draft-leaf', ref).rsplit(':', 1)[1]}"
        if ref.startswith("request:")
        else ref
        for ref in leaves
    }
    drafts = (
        item._as_binding(lambda ref: ids.get(ref, ref)) for item in intent.bindings
    )
    inputs = (
        LogicalInput(value, f"input-{index}", (Source("local"),))
        for index, value in enumerate(sorted(ids.values()))
    )
    validate_forest(drafts, inputs)


def _binding_pending(project, before, after):
    pending = project.pending
    definition = _definition(project)
    if definition is None:
        _validate_draft_forest(after)
        return None
    by_id = {item.id: item for item in definition.inputs}
    members = {
        record.key: tuple(by_id[item_id] for item_id in record.members)
        for record in definition.requests
    }
    if {record.key: record.fingerprint for record in definition.requests} != {
        item.key: item.fingerprint for item in after.requests
    }:
        if pending is not None:
            raise ValidationError("Binding edit does not match adopted request scope")
        _validate_draft_forest(after)
        return None
    _, bindings = after.resolve_relationships(members)
    if pending is None:
        return None
    prior = {item.id for item in before.bindings}
    return replace(
        pending,
        intent_fingerprint=after.fingerprint,
        bindings=tuple(item for item in pending.bindings if item.id not in prior)
        + bindings,
    )


def _artifact_path(output, reserved=()):
    path = absolute(output)
    if (
        path.name == "mona.pending.json"
        or not path.name.endswith(".mona.json")
        or path in reserved
    ):
        raise error(
            ErrorCode.INVALID_PATH, "Use a new output path ending in .mona.json."
        )
    return path


def _capture_materializer(context, snapshot, policy, project):
    contents = {item.content for item in snapshot.inputs}
    lookups = context.storage.find(
        tuple(
            StoreQuery(content.id, content)
            for content in sorted(contents, key=lambda item: item.id)
        ),
        policy=policy,
    )
    locations = [location for lookup in lookups for location in lookup.locations]
    if project is not None:
        pins = {item.id: item.content for item in snapshot.inputs}
        workspace = context.storage.workspace.inspect(project.files, snapshot)
        for entry in workspace.entries:
            if entry.availability is Availability.AVAILABLE and not entry.released:
                status = (
                    LookupStatus.VERIFIED_RECORD
                    if entry.verification is Verification.VERIFIED
                    else LookupStatus.NEEDS_VERIFICATION
                )
                locations.append(
                    LocatedContent(
                        project.files.root / entry.path,
                        StorageTier.WORKSPACE,
                        status,
                        pins[entry.input_id],
                    )
                )
    return context.storage.materializer_for(locations)


def _artifact(context, args):
    explicit = explicit_snapshot(args.snapshot, expected_id=args.expected_snapshot_id)
    project = None if explicit is not None else _project(context)
    definition = explicit if explicit is not None else _require_definition(project)
    scope = input_scope(args)
    output = _artifact_path(
        args.output, () if project is None else project.files.protected_paths
    )
    if args.command == "snapshot-create":
        snapshot = select_snapshot(definition, scope)
        write_snapshot(output, snapshot)
        data = {"output": str(output)}
    else:
        target = (
            absolute(args.target)
            if args.target
            else output.with_name(output.name.removesuffix(".mona.json") + ".data")
        )
        scoped = select_snapshot(definition, scope)
        policy = context.policy(args)
        materializer = _capture_materializer(context, scoped, policy, project)
        captured = AnalysisCapture(materializer).capture(
            definition,
            target=target,
            snapshot_path=output,
            scope=scope,
            policy=policy,
            project=None if project is None else project.files,
            requested_method=PlacementMethod(args.method) if args.method else None,
        )
        snapshot = captured.snapshot
        data = {
            "output": str(output),
            "listing": str(captured.listing_path),
            "target": str(target),
        }
    return Result(
        {
            **data,
            "snapshot_id": snapshot.snapshot_id,
            "dataset_id": snapshot.dataset_id,
            "logical_inputs": len(snapshot.inputs),
        },
        f"Saved {output.name} with {len(snapshot.inputs)} input(s).",
    )


def _listing(context, args):
    explicit = explicit_snapshot(args.snapshot, expected_id=args.expected_snapshot_id)
    project = None if explicit is not None else _project(context)
    definition = explicit if explicit is not None else _require_definition(project)
    scope = input_scope(args)
    if isinstance(definition, Snapshot):
        workspace = context.storage.workspace.inspect(
            ProjectFiles(context.root),
            definition,
            logical_input_ids=tuple(select_input_ids(scope, definition)),
            verify=args.strict,
        )
    else:
        workspace = context.storage.workspace.state(context.root)
    try:
        listing = normalize_listing(
            definition,
            scope,
            workspace=workspace,
            root=context.root,
            require_complete=args.strict,
            require_verified=args.strict,
        )
        status = OperationStatus.SUCCESS
    except IncompleteListingError as exc:
        listing = exc.listing
        status = OperationStatus.PARTIAL
    tables = {table.name: table for table in listing.tables}
    if args.table and args.table not in tables:
        raise error(
            ErrorCode.INVALID_ARGUMENT, "The requested normalized table does not exist."
        )
    if args.output:
        if status is not OperationStatus.SUCCESS:
            raise error(
                ErrorCode.RESOLUTION_INCOMPLETE,
                "A strict listing requires complete, verified inputs.",
            )
        output = absolute(args.output)
        output.mkdir()
        for name, payload in {
            "normalized.json": listing.to_json(),
            **listing.to_tsv(),
        }.items():
            atomic_write(output / name, payload)
    table = tables[args.table or "inputs"]
    encoded = (
        table.to_tsv().decode() if args.format == "tsv" and not args.output else None
    )
    summary = {
        "tables": {name: len(item.rows) for name, item in tables.items()},
        "table": table.name,
    }
    if args.output:
        summary["output"] = str(output)
    return Result(
        summary,
        f"{len(table.rows)} row(s) in {table.name}.",
        status,
        listing.diagnostics if status is not OperationStatus.SUCCESS else (),
        items=table.to_records(),
        tsv=encoded,
        show_items=not args.output,
    )


def run(context, args):
    dispatch = {
        "init": _init,
        "add": _edit,
        "remove": _edit,
        "search": _search,
        "selection": _selection,
        "binding": _binding,
        "snapshot-create": _artifact,
        "capture": _artifact,
        "list": _listing,
    }
    return dispatch[args.command](context, args)
