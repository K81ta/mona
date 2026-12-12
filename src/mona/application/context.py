"""Compose concrete services and keep command execution policy in one place."""

from __future__ import annotations

import os
from pathlib import Path

from mona.contracts.common import ExecutionPolicy, ProjectFiles
from mona.contracts.diagnostics import ErrorCode
from mona.core.snapshot import read_snapshot
from mona.sources.registry import default_registry
from mona.storage.cache import PrivateCache
from mona.storage.external import ExternalRegistry
from mona.storage.service import StorageService
from mona.storage.transfer import TransferEngine
from mona.transport import RetryPolicy

from .result import error


def absolute(value: str | Path) -> Path:
    # Normalize lexical components without following a user-supplied symlink.
    return Path(os.path.abspath(Path(value).expanduser()))


def config_path() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg and Path(xdg).is_absolute() else Path.home() / ".config"
    return base / "mona" / "pools.json"


def project_root(start: Path) -> Path:
    from os.path import lexists

    return next(
        (
            path
            for path in (start, *start.parents)
            if lexists(path / "mona.toml")
            or lexists(path / "inputs.mona.json")
            or lexists(path / "mona.pending.json")
        ),
        start,
    )


def command_root(args) -> Path:
    start = absolute(args.project or Path.cwd())
    if args.command == "init":
        if args.directory and args.project:
            raise error(ErrorCode.INVALID_ARGUMENT, "Specify one project directory.")
        return absolute(args.directory) if args.directory else start
    if (
        args.project
        or getattr(args, "snapshots", ())
        or (
            getattr(args, "snapshot", None)
            and args.command
            in {
                "status",
                "plan",
                "restore",
                "materialize",
                "verify",
                "upstream",
                "list",
                "capture",
                "snapshot-create",
                "rebuild",
                "verify-public",
                "publish",
            }
        )
    ):
        return start
    return project_root(start)


class Context:
    def __init__(
        self, root: Path, *, registry=None, storage=None, provider_transport=None,
        staging_root: Path | None = None, approval_root: Path | None = None,
    ) -> None:
        self.root = root
        self.files = ProjectFiles(root)
        self._retry = RetryPolicy()
        self._owns_registry = registry is None
        self._registry = registry
        self._storage = storage
        self._provider_transport = provider_transport
        self._staging_root = staging_root
        self._approval_root = approval_root
        self._engine = None

    @property
    def registry(self):
        if self._registry is None:
            self._registry = default_registry(transport=self._provider_transport, retry=self._retry)
        return self._registry

    @property
    def storage(self):
        if self._storage is None:
            from .storage_commands import read_pool_specs

            cache = PrivateCache()
            self._storage = StorageService(
                cache=cache,
                pools=read_pool_specs(),
                registrations=ExternalRegistry(cache.root / "external.sqlite3"),
                transfer=TransferEngine(retry=self._retry),
            )
        return self._storage

    @property
    def cache(self):
        return self.storage.cache

    @property
    def pools(self):
        return self.storage.pools

    @property
    def transactions(self):
        return self.storage.transaction

    @property
    def engine(self):
        if self._engine is None:
            from .engine import ExecutionEngine

            self._engine = ExecutionEngine(
                self.root, providers=self.registry, storage=self.storage,
                provider_transport=self._provider_transport, staging_root=self._staging_root,
                approval_root=self._approval_root,
            )
        return self._engine

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        if self._engine is not None:
            self._engine.close()
        if self._owns_registry and self._registry is not None:
            self._registry.close()

    @staticmethod
    def policy(args) -> ExecutionPolicy:
        return ExecutionPolicy(
            offline=getattr(args, "offline", False),
            allow_download=not getattr(args, "no_download", False),
            use_private_cache=not getattr(args, "no_cache", False),
            use_shared_pools=not getattr(args, "no_pools", False),
            write_cache=not getattr(args, "no_cache_write", False),
            allow_copy=not getattr(args, "no_copy", False),
            allow_content_change=getattr(args, "allow_content_change", False),
            max_download_bytes=getattr(args, "max_download_bytes", None),
            allow_unknown_size=getattr(args, "allow_unknown_size", False),
            concurrency=getattr(args, "concurrency", 4),
        )


def explicit_snapshot(value: str | None, *, expected_id: str | None = None):
    from mona.core.canonical import ValidationError

    if value is None:
        if expected_id is not None:
            raise error(ErrorCode.INVALID_ARGUMENT, "--expected-snapshot-id requires a named Snapshot.")
        return None
    try:
        return read_snapshot(absolute(value), expected_id=expected_id)
    except ValidationError:
        raise error(
            ErrorCode.INVALID_SNAPSHOT,
            "The Snapshot is invalid, uses an unsupported schema, or differs from the expected ID.",
        ) from None
