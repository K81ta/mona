"""Scoped storage inventory, registration, redistribution and maintenance."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import asdict, replace
from pathlib import Path

from mona.contracts.cli import ChangeDelta, OperationStatus
from mona.contracts.common import ExecutionPolicy, ProjectFiles, WriteScope
from mona.contracts.diagnostics import Diagnostic, ErrorCode, Severity
from mona.contracts.sources import AdoptionFormat, AdoptionInput
from mona.contracts.storage import (
    InventoryRequest,
    LocatedContent,
    LookupStatus,
    PoolUpdate,
    ProjectMutation,
    RediscoveryRequest,
    RegistrationRequest,
    SharedPoolSpec,
    StorageTier,
    StoreQuery,
    Visibility,
)
from mona.core.canonical import (
    ValidationError,
    atomic_write,
    canonicalize,
    fields,
    loads,
)
from mona.core.models import Content
from mona.core.state import Availability, Verification
from mona.resolution.scope import select_input_ids
from mona.sources.adapters.generic import DelimitedAdapter
from mona.storage.cache import PrivateCache
from mona.storage.inventory import measure_file
from mona.storage.lifecycle import change_placement
from mona.storage.locks import directory_fd, process_lock

from .context import absolute, config_path, explicit_snapshot
from .project_commands import _project, _write
from .result import Result, error
from .scopes import input_scope

_POOL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")


def _pool_data(spec):
    return {
        "name": spec.pool_id,
        "directory": str(spec.root),
        "index": str(spec.index_path),
        "trusted": spec.trusted_readonly,
    }


def read_pool_specs() -> tuple[SharedPoolSpec, ...]:
    path = config_path()
    try:
        data = fields(loads(path.read_bytes()), {"pools"})
    except FileNotFoundError:
        return ()
    except ValidationError:
        raise error(
            ErrorCode.INVALID_ARGUMENT, "The local pool configuration is invalid."
        ) from None
    if not isinstance(data["pools"], list):
        raise error(
            ErrorCode.INVALID_ARGUMENT, "The local pool configuration is invalid."
        )
    specs = []
    names = set()
    for value in data["pools"]:
        entry = fields(value, {"name", "directory", "index", "trusted"})
        name = entry["name"]
        root, index = Path(entry["directory"]), Path(entry["index"])
        if (
            not isinstance(name, str)
            or not _POOL_ID.fullmatch(name)
            or name in names
            or not root.is_absolute()
            or not index.is_absolute()
            or ".." in (*root.parts, *index.parts)
            or type(entry["trusted"]) is not bool
        ):
            raise error(
                ErrorCode.INVALID_ARGUMENT,
                "The local pool configuration contains an invalid entry.",
            )
        names.add(name)
        specs.append(SharedPoolSpec(name, root, index, entry["trusted"]))
    return tuple(specs)


def _update_pool_config(name, *, spec=None, preview=False):
    path = config_path()
    if preview:
        configured = {item.pool_id: item for item in read_pool_specs()}
        if name not in configured:
            raise error(
                ErrorCode.TARGET_NOT_FOUND, "The shared pool is not configured."
            )
        return
    with (
        directory_fd(path.parent, create=True),
        process_lock(path.parent / ".pools.lock"),
    ):
        configured = {item.pool_id: item for item in read_pool_specs()}
        if spec is not None:
            if name in configured and configured[name] != spec:
                raise error(
                    ErrorCode.PATH_CONFLICT,
                    "A different shared pool already uses that name.",
                )
            configured[name] = spec
        elif configured.pop(name, None) is None:
            raise error(
                ErrorCode.TARGET_NOT_FOUND, "The shared pool is not configured."
            )
        payload = {"pools": [_pool_data(configured[key]) for key in sorted(configured)]}
        atomic_write(path, canonicalize(payload) + b"\n", overwrite=True)


def _location(location):
    return {
        "path": str(location.path),
        "tier": location.tier.value,
        "status": location.status.value,
        "content": location.content.to_dict() if location.content else None,
    }


def _inventory(context, args):
    root = absolute(args.directory)
    inventory = context.storage.inventory(InventoryRequest(root, tuple(args.path)))
    rows = tuple(
        {"path": item.path, **item.content.to_dict()} for item in inventory.entries
    )
    return Result(
        {"inventory_id": inventory.inventory_id, "files": len(rows)},
        f"Inventoried {len(rows)} file(s).",
        items=rows,
        show_items=True,
    )


def _registration_inventory(context, root, paths, expected=None):
    inventory = context.storage.inventory(InventoryRequest(root, paths))
    if expected is not None:
        if len(inventory.entries) != 1:
            raise error(
                ErrorCode.INVALID_ARGUMENT,
                "--expected-sha256 requires one regular file.",
            )
        if inventory.entries[0].content.sha256 != expected.lower():
            raise error(
                ErrorCode.CONTENT_MISMATCH,
                "The file does not match the expected SHA-256.",
            )
    return inventory


def _register(context, args):
    manifest = [
        name for name in ("list", "checksums", "metadata") if getattr(args, name)
    ]
    if (
        len(manifest) > 1
        or (manifest and args.paths)
        or (manifest and args.expected_sha256)
    ):
        raise error(
            ErrorCode.INVALID_ARGUMENT,
            "Choose explicit paths or one registration manifest.",
        )
    if not manifest and not args.paths:
        raise error(
            ErrorCode.INVALID_ARGUMENT, "Specify files or a registration manifest."
        )
    root = absolute(args.root) if args.root else context.root
    visibility = Visibility.SHARED if args.public else Visibility.PROJECT_PRIVATE
    registry = context.storage.registrations
    if registry is None:
        raise error(
            ErrorCode.PERMISSION_DENIED, "The external file index is unavailable."
        )
    if manifest:
        selected = manifest[0]
        source = absolute(getattr(args, selected))
        if selected == "metadata":
            batch = DelimitedAdapter().scan(
                AdoptionInput(
                    root, metadata_files=(source,), format=AdoptionFormat.DELIMITED
                ),
                format=AdoptionFormat.DELIMITED,
            )

            def register(index):
                return index.register_metadata(root, batch, visibility=visibility)
        else:
            method = (
                "register_file_list" if selected == "list" else "register_checksums"
            )

            def register(index):
                return getattr(index, method)(root, source, visibility=visibility)

        if args.dry_run:
            # Use the registration validation and measurement on a disposable index.
            from tempfile import TemporaryDirectory

            from mona.storage.external import ExternalRegistry

            with TemporaryDirectory(prefix="mona-register-") as directory:
                locations = register(
                    ExternalRegistry(Path(directory) / "verification.sqlite3")
                )
        else:
            locations = register(registry)
        rows = tuple(_location(item) for item in locations)
    else:
        try:
            paths = tuple(
                (absolute(path) if Path(path).is_absolute() else root / path)
                .relative_to(root)
                .as_posix()
                for path in args.paths
            )
        except ValueError:
            raise error(
                ErrorCode.INVALID_PATH,
                "Every registration path must be inside the specified root.",
            ) from None
        inventory = _registration_inventory(context, root, paths, args.expected_sha256)
        if args.dry_run:
            rows = tuple(
                {"path": item.path, "content": item.content.to_dict()}
                for item in inventory.entries
            )
        else:
            locations = context.storage.register(
                RegistrationRequest(root, inventory, visibility)
            )
            rows = tuple(_location(item) for item in locations)
    message = "Registration preview" if args.dry_run else "Registered"
    return Result(
        {"files": len(rows), "dry_run": args.dry_run},
        f"{message}: {len(rows)} file(s).",
        items=rows,
        show_items=True,
    )


def _rediscover(context, args):
    project = _project(context)
    snapshot = project.snapshot
    if snapshot is None:
        raise error(
            ErrorCode.INVALID_SNAPSHOT, "Rediscovery requires a fixed Snapshot."
        )
    search_root = absolute(args.directory)
    if not search_root.is_dir():
        raise error(
            ErrorCode.TARGET_NOT_FOUND, "The supplied search directory does not exist."
        )
    ids = select_input_ids(input_scope(args), snapshot)
    by_content = defaultdict(list)
    for item in snapshot.inputs:
        if item.id in ids:
            by_content[item.content].append(item)
    discovered = context.storage.rediscover(
        RediscoveryRequest(tuple(by_content), (search_root,)),
        policy=replace(
            context.policy(args), use_private_cache=False, use_shared_pools=False
        ),
    )
    matches = defaultdict(list)
    for item in discovered:
        if item.path.is_relative_to(search_root) and item.content in by_content:
            matches[item.content].append(item.path)
    if args.adopt_placement and not args.apply:
        raise error(
            ErrorCode.INVALID_ARGUMENT,
            "Use --apply with --adopt-placement after reviewing the matches.",
        )
    delta = None
    mapped = {content: sorted(set(locations)) for content, locations in matches.items()}
    if args.apply:
        if any(len(paths) != 1 for paths in mapped.values()):
            raise error(
                ErrorCode.SOURCE_AMBIGUOUS,
                "More than one path matches an input. Narrow the search directory.",
            )
        if args.adopt_placement:
            if project.pending is not None:
                raise error(
                    ErrorCode.PENDING_CONFLICT,
                    "Complete acquisition before adopting a new layout.",
                )
            if set(mapped) != set(by_content):
                raise error(
                    ErrorCode.CONTENT_MISSING,
                    "Every selected input needs a match for a layout change.",
                )
            try:
                paths = {
                    item.id: locations[0].relative_to(context.root).as_posix()
                    for content, locations in mapped.items()
                    for item in by_content[content]
                }
                revised = change_placement(snapshot, paths)
                context.files.validate_write_scopes(
                    (
                        WriteScope(
                            context.root, tuple(item.path for item in revised.inputs)
                        ),
                    )
                )
            except ValueError:
                raise error(
                    ErrorCode.INVALID_PATH,
                    "New placements must be distinct paths inside the project.",
                ) from None
            for content, locations in mapped.items():
                if measure_file(locations[0]) != content:
                    raise error(
                        ErrorCode.CONTENT_MISMATCH,
                        "A relocated input changed before the new paths were adopted.",
                    )
            _write(context, project, ProjectMutation(snapshot=revised))
            delta = ChangeDelta(
                {"snapshot_id": snapshot.snapshot_id},
                {"snapshot_id": revised.snapshot_id},
            )
        else:
            for content, locations in mapped.items():
                context.storage.workspace.reassociate(content, locations[0])
    rows = tuple(
        {"logical_input_id": item.id, "path": str(path), "content_id": content.id}
        for content, paths in mapped.items()
        for path in paths
        for item in by_content[content]
    )
    available = sum(len(by_content[content]) for content in mapped)
    status = (
        OperationStatus.SUCCESS
        if available == len(ids)
        else OperationStatus.PARTIAL
        if available
        else OperationStatus.UNRESOLVED
    )
    diagnostics = (
        ()
        if status is OperationStatus.SUCCESS
        else (
            Diagnostic(
                ErrorCode.CONTENT_MISSING,
                "The supplied directory does not contain a match for every scoped input.",
                Severity.WARNING,
            ),
        )
    )
    return Result(
        {
            "selected_inputs": len(ids),
            "matched_inputs": available,
            "applied": args.apply,
        },
        f"Matched {available} of {len(ids)} input(s).",
        status,
        diagnostics,
        delta=delta,
        items=rows,
        show_items=True,
    )


def _rebuild(context, args):
    snapshot = explicit_snapshot(args.snapshot, expected_id=args.expected_snapshot_id)
    if snapshot is None:
        snapshot = _project(context).snapshot
    if snapshot is None:
        raise error(
            ErrorCode.INVALID_SNAPSHOT,
            "Rebuilding workspace state requires a fixed Snapshot.",
        )
    files = ProjectFiles(absolute(args.target)) if args.target else context.files
    state = context.storage.workspace.rebuild(files, snapshot, verify=args.verify)
    visible = sum(row.availability is Availability.AVAILABLE for row in state.entries)
    return Result(
        {
            "snapshot_id": state.snapshot_id,
            "available_inputs": visible,
            "inputs": len(state.entries),
        },
        f"Rebuilt local state for {len(state.entries)} input(s).",
    )


def _content(value):
    sha256, sep, size = value.removeprefix("sha256:").partition(":")
    if not sep:
        raise error(
            ErrorCode.INVALID_ARGUMENT, "Specify cached content as SHA256:BYTES."
        )
    return Content(sha256.lower(), int(size))


def _verification(records):
    records = tuple(records)
    rows = tuple(
        {
            "content": item.expected.to_dict(),
            "availability": item.availability.value,
            "verification": item.verification.value,
            "measured": item.measured.to_dict() if item.measured else None,
        }
        for item in records
    )
    good = sum(item.verification is Verification.VERIFIED for item in records)
    diagnostics = tuple(
        diagnostic for item in records for diagnostic in item.diagnostics
    )
    if good != len(rows) and not diagnostics:
        diagnostics = (
            Diagnostic(
                ErrorCode.CONTENT_MISMATCH, "Some requested content did not verify."
            ),
        )
    status = (
        OperationStatus.SUCCESS
        if good == len(rows)
        else OperationStatus.PARTIAL
        if good
        else OperationStatus.FAILED
    )
    return Result(
        {"verified": good, "contents": len(rows)},
        f"Verified {good} of {len(rows)} content object(s).",
        status,
        diagnostics,
        items=rows,
    )


def _recovery_paths(context, contents, explicit):
    paths = defaultdict(set)
    fixed = set(contents)
    if (context.root / context.files.snapshot).is_file():
        snapshot = _project(context).snapshot
        for item in snapshot.inputs:
            if item.content in fixed:
                paths[item.content].add(context.root / item.path)
    for candidate in explicit:
        path = absolute(candidate)
        content = measure_file(path)
        if content in fixed:
            paths[content].add(path)
    queries = tuple(StoreQuery(content.id, content) for content in contents)
    policy = ExecutionPolicy(offline=True, use_private_cache=False, write_cache=False)
    for lookup in context.storage.find_recovery(queries, policy=policy):
        for location in lookup.locations:
            if location.content in fixed and location.tier in {
                StorageTier.SHARED_POOL,
                StorageTier.REGISTERED,
            }:
                paths[location.content].add(location.path)
    return paths


def _cache(context, args):
    cache = context.cache
    if args.action in {"usage", "rebuild"}:
        stats = cache.usage() if args.action == "usage" else cache.rebuild_index()
        return Result(
            asdict(stats),
            f"Cache has {stats.entries} object(s), {stats.logical_bytes} logical bytes.",
        )
    try:
        contents = tuple(dict.fromkeys(map(_content, args.contents)))
    except ValueError:
        raise error(
            ErrorCode.INVALID_ARGUMENT,
            "Specify a SHA-256 digest and a nonnegative decimal byte count.",
        ) from None
    if args.action == "verify":
        return _verification(cache.verify(contents or cache.contents()))
    recovery = _recovery_paths(context, contents, args.recovery)
    # Mona places private CAS content by reflink or copy. Symlinks require a
    # trusted read-only shared pool; independent aliases are checked by the CAS.
    removable = PrivateCache(
        cache.root,
        enabled=cache.enabled,
        read_only=cache.read_only,
        active_references=lambda _: False,
        recovery_paths=lambda content: recovery[content],
    )
    plan = removable.plan_removal(contents)
    diagnostics = tuple(
        diagnostic for item in plan.items for diagnostic in item.diagnostics
    )
    rows = tuple(
        {
            "content_id": item.content.id,
            "size": item.content.size,
            "safe": item.safe,
            "codes": [diagnostic.code.value for diagnostic in item.diagnostics],
        }
        for item in plan.items
    )
    safe = sum(item.safe for item in plan.items)
    if not args.apply:
        status = (
            OperationStatus.SUCCESS
            if safe == len(rows)
            else OperationStatus.PARTIAL
            if safe
            else OperationStatus.FAILED
        )
        return Result(
            {
                "removable": safe,
                "possible_reclaimable_bytes": plan.total_reclaimable_bytes,
            },
            f"{safe} of {len(rows)} content object(s) can be removed.",
            status,
            diagnostics,
            items=rows,
            show_items=True,
        )
    if diagnostics:
        raise error(diagnostics[0].code, diagnostics[0].message)
    before = asdict(cache.usage())
    stats = removable.remove(plan)
    return Result(
        {"removed": len(plan.items), **asdict(stats)},
        f"Removed {len(plan.items)} cache object(s).",
        delta=ChangeDelta(before, asdict(stats)),
        items=rows,
    )


def _pool(context, args):
    if args.action == "list":
        rows = tuple(_pool_data(spec) for spec in read_pool_specs())
        return Result(
            {"pools": len(rows)},
            f"{len(rows)} configured shared pool(s).",
            items=rows,
            show_items=True,
        )
    if not _POOL_ID.fullmatch(args.name):
        raise error(
            ErrorCode.INVALID_ARGUMENT,
            "Use letters, numbers, dots, dashes and underscores in a pool name.",
        )
    if args.action == "add":
        root = absolute(args.directory)
        if not root.is_dir():
            raise error(
                ErrorCode.TARGET_NOT_FOUND, "The shared pool directory does not exist."
            )
        spec = SharedPoolSpec(args.name, root, root / ".mona-pool.json", args.trusted)
        _update_pool_config(args.name, spec=spec)
        return Result(_pool_data(spec), "Configured the shared pool.")
    if args.action == "remove":
        _update_pool_config(args.name, preview=not args.apply)
        return Result(
            {"name": args.name, "applied": args.apply},
            "Removed the configuration entry."
            if args.apply
            else "Use --apply to remove the configuration entry.",
        )
    spec = next(
        (pool.spec for pool in context.pools if pool.spec.pool_id == args.name), None
    )
    if spec is None:
        raise error(ErrorCode.TARGET_NOT_FOUND, "The shared pool is not configured.")
    admin = context.storage.pool_admin
    if args.action == "verify":
        return _verification(admin.verify_index(spec))
    if args.action == "rebuild":
        index_id = admin.rebuild_index(spec)
        return Result({"index_id": index_id}, "Rebuilt the shared pool index.")
    locations = tuple(
        LocatedContent(
            absolute(path),
            StorageTier.REGISTERED,
            LookupStatus.VERIFIED_RECORD,
            measure_file(absolute(path)),
        )
        for path in args.paths
    )
    plan = admin.plan_update(PoolUpdate(spec, locations))
    if plan.diagnostics:
        return Result(status=OperationStatus.FAILED, diagnostics=plan.diagnostics)
    index_id = admin.apply_update(plan) if args.apply else plan.expected_index_id
    return Result(
        {"index_id": index_id, "files": len(locations), "applied": args.apply},
        "Published the shared pool update."
        if args.apply
        else "Reviewed the shared pool update.",
        items=tuple(_location(item) for item in locations),
        show_items=not args.apply,
    )


def run(context, args):
    dispatch = {
        "inventory": _inventory,
        "register": _register,
        "rediscover": _rediscover,
        "rebuild": _rebuild,
        "cache": _cache,
        "pool": _pool,
    }
    return dispatch[args.command](context, args)
