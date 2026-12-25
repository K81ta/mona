"""Static shared pool indices for offline readers and explicit operator writes."""

from __future__ import annotations

import errno
import os
import re
import secrets
import shutil
import sqlite3
import sys
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError
from mona.contracts.storage import (
    FileVerification,
    InventoryEntry,
    LocatedContent,
    LookupStatus,
    PoolUpdate,
    PoolUpdatePlan,
    SharedPoolSpec,
    StorageTier,
    StoreLookup,
    StoreQuery,
)
from mona.core.canonical import (
    ValidationError,
    canonicalize,
    digest,
    fields,
    loads,
    relative_path,
    text,
)
from mona.core.models import Content
from mona.core.state import (
    Availability,
    FileIdentity,
    Verification,
    _directory,
    _open_regular,
    _read_metadata,
    _unchanged,
)
from mona.storage.inventory import (
    _measure,
    inventory_from_entries,
    query_content,
    scoped_identity,
    verify_scoped_file,
)
from mona.storage.locks import directory_fd, process_lock

_INDEX_SCHEMA = "mona.pool-index/1"
_GENERATION = re.compile(r"generation-[0-9a-f]{32}")
_INDEX_ID = re.compile(r"pool-index:sha256:[0-9a-f]{64}")
_DATABASE = "index.sqlite3"
_MANIFEST = "files.json"
_OBJECTS = ".mona-pool-objects"
_SCHEMA = {
    "metadata": "CREATE TABLE metadata (schema TEXT NOT NULL, pool TEXT NOT NULL, index_id TEXT NOT NULL)",
    "files": """CREATE TABLE files (
        content_id TEXT NOT NULL, size INTEGER NOT NULL, path TEXT NOT NULL, identity BLOB NOT NULL,
        PRIMARY KEY (content_id, size, path)
    ) WITHOUT ROWID""",
}


@dataclass(frozen=True, slots=True)
class _ActiveIndex:
    generation: str
    index_id: str


def _index_path(spec: SharedPoolSpec) -> Path:
    return spec.index_path.absolute()


def _generations(spec: SharedPoolSpec) -> Path:
    return _index_path(spec).with_name(f".{spec.index_path.name}.generations")


def _active(spec: SharedPoolSpec) -> _ActiveIndex | None:
    index = _index_path(spec)
    for _ in range(3):
        try:
            with (
                directory_fd(index.parent) as parent,
                _open_regular(parent, index.name) as (stream, info),
            ):
                value = stream.read(4097)
                if len(value) > 4096:
                    raise ValidationError(
                        "The active shared pool pointer exceeded its length limit"
                    )
                if _unchanged(parent, index.name, stream.fileno(), info):
                    break
        except FileNotFoundError:
            return None
        except OSError as exc:
            if exc.errno != errno.EAGAIN:
                raise
    else:
        raise ValidationError("The active shared pool pointer changed during reading")
    pointer = fields(loads(value), {"schema", "pool", "generation", "index_id"})
    if (
        pointer["schema"] != _INDEX_SCHEMA
        or pointer["pool"] != spec.pool_id
        or _GENERATION.fullmatch(text(pointer["generation"])) is None
        or _INDEX_ID.fullmatch(text(pointer["index_id"])) is None
    ):
        raise ValidationError("Invalid shared pool index pointer")
    return _ActiveIndex(pointer["generation"], pointer["index_id"])


def _index_id(spec: SharedPoolSpec, entries: tuple[InventoryEntry, ...]) -> str:
    return digest(
        "pool-index", [spec.pool_id, inventory_from_entries(entries).inventory_id]
    )


def _manifest(
    spec: SharedPoolSpec, active: _ActiveIndex | None
) -> tuple[InventoryEntry, ...]:
    if active is None:
        return ()
    with (
        directory_fd(_generations(spec)) as generations,
        _directory(active.generation, parent=generations) as generation,
    ):
        value = _read_metadata(generation, _MANIFEST)
    if value is None:
        raise ValidationError("The active pool file manifest is missing")
    rows = loads(value)
    if not isinstance(rows, list):
        raise ValidationError("The pool file manifest must be an array")
    entries = []
    for value in rows:
        row = fields(value, {"path", "content"})
        entries.append(
            InventoryEntry(
                relative_path(row["path"]), Content.from_dict(row["content"])
            )
        )
    ordered = inventory_from_entries(entries).entries
    if len(ordered) != len(entries) or _index_id(spec, ordered) != active.index_id:
        raise ValidationError(
            "The active pool file manifest does not match its index digest"
        )
    return ordered


def _pool_issue() -> Diagnostic:
    return Diagnostic(
        ErrorCode.POOL_UNTRUSTED,
        "The configured shared pool index could not be read safely.",
    )


@contextmanager
def _read_database(spec: SharedPoolSpec, active: _ActiveIndex):
    generations = _generations(spec)
    relative = f"{active.generation}/{_DATABASE}"
    database = generations / relative
    with (
        directory_fd(generations) as parent,
        _directory(active.generation, parent=parent) as generation,
        _open_regular(generation, _DATABASE) as (stream, opened),
    ):
        identity = FileIdentity.from_stat(opened)
        fd_path = Path(f"/proc/self/fd/{stream.fileno()}")
        if sys.platform == "linux" and fd_path.exists():
            database = fd_path
        with closing(
            sqlite3.connect(f"{database.as_uri()}?mode=ro&immutable=1", uri=True)
        ) as conn:
            if scoped_identity(generations, relative) != identity:
                raise ValidationError(
                    "The shared pool index file changed before lookup"
                )
            conn.execute("PRAGMA trusted_schema = OFF")
            schema = conn.execute(
                "SELECT name, type, sql FROM sqlite_schema WHERE name IN ('files', 'metadata')"
            )
            if {name: (kind, sql) for name, kind, sql in schema} != {
                name: ("table", sql) for name, sql in _SCHEMA.items()
            }:
                raise ValidationError("The shared pool index schema is unsupported")
            rows = conn.execute(
                "SELECT schema, pool, index_id FROM metadata LIMIT 2"
            ).fetchall()
            if rows != [(_INDEX_SCHEMA, spec.pool_id, active.index_id)]:
                raise ValidationError(
                    "The shared pool index header disagrees with its pointer"
                )
            yield conn
            if scoped_identity(generations, relative) != identity:
                raise ValidationError(
                    "The shared pool index file changed during lookup"
                )


class StaticSharedPool:
    """Look up pinned bytes through an immutable on-disk index."""

    def __init__(self, spec: SharedPoolSpec) -> None:
        text(spec.pool_id)
        self._spec = spec

    @property
    def spec(self) -> SharedPoolSpec:
        return self._spec

    def _lookup(
        self,
        conn: sqlite3.Connection,
        content: Content,
        index_id: str,
    ) -> tuple[LocatedContent, ...]:
        root = self.spec.root.absolute()
        located = []
        for raw_path, wire in conn.execute(
            "SELECT path, identity FROM files WHERE content_id=? AND size=? ORDER BY path",
            (content.id, content.size),
        ):
            path = relative_path(raw_path)
            recorded = FileIdentity(
                **fields(
                    loads(wire), {"device", "inode", "size", "mtime_ns", "ctime_ns"}
                )
            )
            if recorded.size != str(content.size):
                raise ValidationError(
                    "The indexed Content size disagrees with the file record"
                )
            try:
                current = scoped_identity(root, path)
            except FileNotFoundError:
                status = LookupStatus.MISSING
            except OSError:
                status = LookupStatus.UNAVAILABLE
            else:
                if current.size != recorded.size:
                    status = LookupStatus.UNAVAILABLE
                elif current == recorded:
                    status = LookupStatus.VERIFIED_RECORD
                else:
                    status = LookupStatus.NEEDS_VERIFICATION
            trusted = (
                self.spec.trusted_readonly and status is LookupStatus.VERIFIED_RECORD
            )
            located.append(
                LocatedContent(
                    root / path,
                    StorageTier.SHARED_POOL,
                    status,
                    content,
                    index_id,
                    trusted,
                )
            )
        return tuple(located)

    def find(self, queries: tuple[StoreQuery, ...]) -> tuple[StoreLookup, ...]:
        matched = tuple((query, query_content(query)) for query in queries)
        found: dict[Content, tuple[LocatedContent, ...]] = {}
        diagnostics: tuple[Diagnostic, ...] = ()
        if any(content is not None for _, content in matched):
            try:
                if active := _active(self.spec):
                    with _read_database(self.spec, active) as conn:
                        for _, content in matched:
                            if content is not None and content not in found:
                                found[content] = self._lookup(
                                    conn, content, active.index_id
                                )
                    if _active(self.spec) != active:
                        raise ValidationError("The active shared pool generation changed during lookup")
            except (OSError, TypeError, ValueError, sqlite3.Error):
                found.clear()
                diagnostics = (_pool_issue(),)
        return tuple(
            StoreLookup(query.key, found.get(content, ()), diagnostics)
            for query, content in matched
        )

    def verify_location(
        self, location: LocatedContent, *, expected: Content
    ) -> FileVerification:
        if location.content == expected and (indexed := self.match_locations((location,)).get(location)):
            return self._verify_indexed(indexed, expected)
        return FileVerification(
            expected,
            Availability.UNKNOWN,
            Verification.UNKNOWN,
            diagnostics=(_pool_issue(),),
        )

    def match_locations(self, locations: tuple[LocatedContent, ...]) -> dict[LocatedContent, LocatedContent]:
        """Match a batch of observed locations to one current index generation."""
        selected = tuple(
            location for location in locations
            if location.tier is StorageTier.SHARED_POOL and location.content is not None
            and location.path.is_relative_to(self.spec.root.absolute())
        )
        contents = dict.fromkeys(location.content for location in selected)
        lookups = self.find(tuple(StoreQuery(content.id, content) for content in contents)) if contents else ()
        indexed = {
            (location.content, location.path, location.index_id): location
            for lookup in lookups for location in lookup.locations
        }
        return {
            location: match for location in selected
            if (match := indexed.get((location.content, location.path, location.index_id))) is not None
        }

    def _verify_indexed(
        self, location: LocatedContent, expected: Content
    ) -> FileVerification:
        root = self.spec.root.absolute()
        return verify_scoped_file(
            root, location.path.relative_to(root).as_posix(), expected=expected
        )

    def verify(self, contents: tuple[Content, ...]) -> tuple[FileVerification, ...]:
        lookups = self.find(
            tuple(StoreQuery(content.id, content) for content in contents)
        )
        results = []
        for expected, lookup in zip(contents, lookups, strict=True):
            result = FileVerification(
                expected,
                Availability.UNKNOWN if lookup.diagnostics else Availability.MISSING,
                Verification.NOT_CHECKED,
                diagnostics=lookup.diagnostics
                or (
                    Diagnostic(
                        ErrorCode.CONTENT_MISSING, "The pool has no indexed copy."
                    ),
                ),
            )
            for location in lookup.locations:
                checked = self._verify_indexed(location, expected)
                if checked.verification is Verification.VERIFIED:
                    result = checked
                    break
                if (
                    result.availability is Availability.MISSING
                    or checked.availability is Availability.AVAILABLE
                ):
                    result = checked
            results.append(result)
        return tuple(results)


def _sync_directory(path: Path) -> None:
    with directory_fd(path) as fd:
        os.fsync(fd)


def _shareable_file(path: Path, data: bytes) -> None:
    with path.open("xb") as stream:
        stream.write(data)
        os.fchmod(stream.fileno(), 0o444)
        stream.flush()
        os.fsync(stream.fileno())


def _publish(
    spec: SharedPoolSpec,
    entries: tuple[InventoryEntry, ...],
    identities: dict[str, FileIdentity],
) -> str:
    index = _index_path(spec)
    generations = _generations(spec)
    try:
        generations.mkdir(mode=0o755)
    except FileExistsError:
        pass
    else:
        generations.chmod(0o755)
    name = f"generation-{secrets.token_hex(16)}"
    with directory_fd(generations) as fd:
        os.mkdir(name, mode=0o700, dir_fd=fd)
    generation = generations / name
    staged_pointer = index.with_name(f".mona-stage-{secrets.token_hex(16)}")
    index_id = _index_id(spec, entries)
    published = False
    try:
        database = generation / _DATABASE
        with closing(sqlite3.connect(database)) as conn, conn:
            conn.execute(_SCHEMA["metadata"])
            conn.execute(
                "INSERT INTO metadata VALUES (?, ?, ?)",
                (_INDEX_SCHEMA, spec.pool_id, index_id),
            )
            conn.execute(_SCHEMA["files"])
            conn.executemany(
                "INSERT INTO files VALUES (?, ?, ?, ?)",
                (
                    (
                        entry.content.id,
                        entry.content.size,
                        entry.path,
                        canonicalize(identities[entry.path].to_json()),
                    )
                    for entry in entries
                ),
            )
        with database.open("rb") as stream:
            os.fchmod(stream.fileno(), 0o444)
            os.fsync(stream.fileno())
        _shareable_file(
            generation / _MANIFEST,
            canonicalize(
                [
                    {"path": entry.path, "content": entry.content.to_dict()}
                    for entry in entries
                ]
            ),
        )
        generation.chmod(0o755)
        _sync_directory(generation)
        _sync_directory(generations)
        _shareable_file(
            staged_pointer,
            canonicalize(
                {
                    "schema": _INDEX_SCHEMA,
                    "pool": spec.pool_id,
                    "generation": name,
                    "index_id": index_id,
                }
            ),
        )
        os.replace(staged_pointer, index)
        published = True
        _sync_directory(index.parent)
        return index_id
    finally:
        staged_pointer.unlink(missing_ok=True)
        if not published:
            generation.chmod(0o700)
            shutil.rmtree(generation)


@contextmanager
def _shared_directory(parent: int, name: str):
    try:
        os.mkdir(name, mode=0o755, dir_fd=parent)
    except FileExistsError:
        created = False
    else:
        created = True
    with _directory(name, parent=parent) as fd:
        if created:
            os.fchmod(fd, 0o755)
            os.fsync(parent)
        yield fd


@contextmanager
def _shared_path(path: Path):
    """Create only missing components and reject an existing symlink anywhere in the path."""
    if ".." in path.parts:
        raise ValidationError("A shared pool directory requires a normalized path")
    with ExitStack() as stack:
        try:
            fd = stack.enter_context(directory_fd(path))
        except FileNotFoundError:
            parent = stack.enter_context(_shared_path(path.parent))
            fd = stack.enter_context(_shared_directory(parent, path.name))
        yield fd


def _object_path(content: Content) -> str:
    return f"{_OBJECTS}/{content.sha256[:2]}/{content.sha256}"


def _stage_object(root: Path, source: Path, expected: Content) -> None:
    name = expected.sha256
    with (
        directory_fd(root) as root_fd,
        _shared_directory(root_fd, _OBJECTS) as objects,
        _shared_directory(objects, name[:2]) as parent,
    ):
        staged = f".mona-stage-{secrets.token_hex(16)}"
        fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                measured, _, _ = _measure(
                    source.parent, relative_path(source.name), copy_to=stream
                )
                if measured != expected:
                    raise ValidationError(
                        "The pool source bytes do not match the requested Content"
                    )
                os.fchmod(stream.fileno(), 0o444)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(
                    staged,
                    name,
                    src_dir_fd=parent,
                    dst_dir_fd=parent,
                    follow_symlinks=False,
                )
            except FileExistsError:
                if _measure(root, _object_path(expected))[0] != expected:
                    raise ValidationError(
                        "The managed pool object disagrees with its Content key"
                    )
            else:
                os.fsync(parent)
        finally:
            os.unlink(staged, dir_fd=parent)


class StaticSharedPoolAdmin:
    """Publish explicitly authorized files as one complete, replaceable index generation."""

    def plan_update(self, update: PoolUpdate) -> PoolUpdatePlan:
        expected_index_id = None
        try:
            text(update.pool.pool_id)
            if active := _active(update.pool):
                expected_index_id = active.index_id
            root = update.pool.root.absolute()
            for addition in update.add:
                if addition.content is None:
                    raise ValidationError("Each pool addition requires a Content pin")
                source = addition.path.absolute()
                if source.is_relative_to(root):
                    if self._internal_path(update.pool, source) is None:
                        raise ValidationError(
                            "Pool administration metadata cannot be published as data"
                        )
                    size = scoped_identity(
                        root, source.relative_to(root).as_posix()
                    ).size
                else:
                    size = scoped_identity(source.parent, source.name).size
                if size != str(addition.content.size):
                    raise ValidationError(
                        "A pool addition differs from the requested file size"
                    )
        except (OSError, TypeError, ValueError):
            return PoolUpdatePlan(
                update,
                expected_index_id,
                (
                    Diagnostic(
                        ErrorCode.INVALID_ARGUMENT,
                        "A shared pool update contains an unavailable or invalid source or index.",
                    ),
                ),
            )
        return PoolUpdatePlan(update, expected_index_id)

    @staticmethod
    def _internal_path(pool: SharedPoolSpec, source: Path) -> str | None:
        index = _index_path(pool)
        if source in {
            index,
            index.with_name(f".{index.name}.lock"),
        } or source.is_relative_to(_generations(pool)):
            return None
        return relative_path(source.relative_to(pool.root.absolute()).as_posix())

    def apply_update(self, plan: PoolUpdatePlan) -> str:
        if plan.diagnostics:
            raise OperationError(plan.diagnostics[0])
        return self._apply(plan.update, expected_index_id=plan.expected_index_id)

    def rebuild_index(self, pool: SharedPoolSpec) -> str:
        plan = self.plan_update(PoolUpdate(pool))
        return self.apply_update(plan)

    def verify_index(self, pool: SharedPoolSpec) -> tuple[FileVerification, ...]:
        """Verify the active index and every registered path without publishing a generation."""
        try:
            active = _active(pool)
            if active is None:
                raise ValidationError("The shared pool has no active index")
            entries = _manifest(pool, active)
            with _read_database(pool, active) as conn:
                rows = conn.execute(
                    "SELECT content_id, size, path FROM files ORDER BY path"
                ).fetchall()
                if rows != [
                    (entry.content.id, entry.content.size, entry.path)
                    for entry in entries
                ]:
                    raise ValidationError(
                        "The shared pool index disagrees with its registered paths"
                    )
        except (OSError, TypeError, ValueError, sqlite3.Error) as exc:
            raise OperationError(_pool_issue()) from exc
        return tuple(
            verify_scoped_file(pool.root.absolute(), entry.path, expected=entry.content)
            for entry in entries
        )

    def _apply(self, update: PoolUpdate, *, expected_index_id: str | None) -> str:
        pool = update.pool
        root = pool.root.absolute()
        index = _index_path(pool)
        with (
            _shared_path(root),
            _shared_path(index.parent),
            process_lock(index.with_name(f".{index.name}.lock")),
        ):
            active = _active(pool)
            if (active.index_id if active else None) != expected_index_id:
                raise OperationError(
                    Diagnostic(
                        ErrorCode.TRANSACTION_CONFLICT,
                        "The shared pool changed after planning.",
                    )
                )
            removed = set(update.remove)
            wanted = {
                entry.path: entry.content
                for entry in _manifest(pool, active)
                if entry.content not in removed
            }
            staged: dict[str, Path] = {}
            added: dict[str, Content] = {}
            for addition in update.add:
                expected = addition.content
                if expected is None:
                    raise ValidationError("Each pool addition requires a Content pin")
                source = addition.path.absolute()
                if source.is_relative_to(root):
                    path = self._internal_path(pool, source)
                    if path is None:
                        raise ValidationError(
                            "Pool administration metadata cannot be published as data"
                        )
                else:
                    path = _object_path(expected)
                    staged[path] = source
                if path in added and added[path] != expected:
                    raise ValidationError(
                        "Pool additions supply conflicting Content for the same path"
                    )
                added[path] = expected
            wanted.update(added)
            identities = {}
            entries = tuple(
                InventoryEntry(path, wanted[path]) for path in sorted(wanted)
            )
            for entry in entries:
                if entry.path not in staged:
                    measured, identity, _ = _measure(root, entry.path)
                    if measured != entry.content:
                        raise ValidationError(
                            "Pool file bytes do not match the requested Content"
                        )
                    identities[entry.path] = identity
            for path, source in staged.items():
                _stage_object(root, source, wanted[path])
                identities[path] = scoped_identity(root, path)
            if any(
                scoped_identity(root, path) != recorded
                for path, recorded in identities.items()
            ):
                raise ValidationError("A pool file changed during index publication")
            return _publish(pool, entries, identities)
