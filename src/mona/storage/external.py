"""A private, persistent index of verified files left in their original locations."""

from __future__ import annotations

import os
import re
import sqlite3
import stat
from collections.abc import Iterable
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from mona.contracts.diagnostics import Diagnostic, ErrorCode
from mona.contracts.sources import AdoptionBatch, ChecksumEvidence, EvidenceBasis
from mona.contracts.storage import (
    FileVerification,
    InventoryRequest,
    LocatedContent,
    LookupStatus,
    RegistrationRequest,
    StorageTier,
    StoreLookup,
    StoreQuery,
    Visibility,
)
from mona.core.canonical import (
    ValidationError,
    canonicalize,
    digest,
    fields,
    loads,
    relative_path,
)
from mona.core.models import CHECKSUM_LENGTHS, Content
from mona.core.state import Availability, FileIdentity, Verification
from mona.storage.inventory import (
    _measure,
    inventory_from_entries,
    query_content,
    scoped_files,
    scoped_identity,
    verify_scoped_file,
)
from mona.storage.locks import directory_fd

_APPLICATION_ID = 0x4D4F4E52  # MONR
_COLUMNS = "root, path, sha256, size, identity, visibility"
_CHECKSUM_LINE = re.compile(r"([0-9a-fA-F]+) [ *](.+)")
_TAGGED_CHECKSUM_LINE = re.compile(
    r"(MD5|SHA1|SHA256|SHA512) \((.+)\) = ([0-9a-fA-F]+)", re.IGNORECASE
)
_CHECKSUM_ALGORITHMS = {width: name for name, width in CHECKSUM_LENGTHS.items()}
_SCHEMA = {
    "files": (
        "table",
        """CREATE TABLE files (
        root TEXT NOT NULL, path TEXT NOT NULL, absolute_path TEXT NOT NULL,
        sha256 TEXT NOT NULL, size INTEGER NOT NULL, identity BLOB NOT NULL,
        visibility TEXT NOT NULL, PRIMARY KEY (root, path)
    ) WITHOUT ROWID""",
    ),
    "files_content": ("index", "CREATE INDEX files_content ON files (sha256, size)"),
    "files_name": (
        "index",
        "CREATE INDEX files_name ON files (absolute_path, sha256, size)",
    ),
}


@dataclass(frozen=True, slots=True)
class _Registration:
    root: Path
    path: str
    content: Content
    identity: FileIdentity
    visibility: Visibility

    @property
    def absolute_path(self) -> Path:
        return self.root / self.path

    def location(self, status: LookupStatus) -> LocatedContent:
        index_id = digest(
            "registration", [str(self.root), self.path, self.content.to_dict()]
        )
        return LocatedContent(
            self.absolute_path, StorageTier.REGISTERED, status, self.content, index_id
        )

    @classmethod
    def from_row(cls, row: tuple) -> _Registration:
        root, path, sha256, size, identity, visibility = row
        root = Path(root)
        if not root.is_absolute() or ".." in root.parts:
            raise ValidationError(
                "An external registration requires a normalized absolute root"
            )
        identity_values = fields(
            loads(identity), {"device", "inode", "size", "mtime_ns", "ctime_ns"}
        )
        return cls(
            root,
            relative_path(path),
            Content(sha256, size),
            FileIdentity(**identity_values),
            Visibility(visibility),
        )


class ExternalRegistry:
    """Keep registration metadata local and recheck only requested paths during lookup."""

    def __init__(self, index_path: Path) -> None:
        self.index_path = Path(index_path).absolute()

    def _index_files(self) -> set[Path]:
        return {
            self.index_path.with_name(self.index_path.name + suffix)
            for suffix in ("", "-journal", "-wal", "-shm")
        }

    @contextmanager
    def _connect(self, *, write: bool = False):
        with directory_fd(self.index_path.parent, create=write) as parent:
            if write:
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                try:
                    fd = os.open(self.index_path.name, flags, 0o600, dir_fd=parent)
                except FileExistsError:
                    pass
                else:
                    os.close(fd)
            info = os.stat(self.index_path.name, dir_fd=parent, follow_symlinks=False)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) & 0o077
        ):
            raise ValidationError(
                "The external registration index must be a private regular file"
            )
        mode = "rw" if write else "ro"
        with closing(
            sqlite3.connect(f"{self.index_path.as_uri()}?mode={mode}", uri=True)
        ) as conn:
            with directory_fd(self.index_path.parent) as parent:
                current = os.stat(
                    self.index_path.name, dir_fd=parent, follow_symlinks=False
                )
            if not os.path.samestat(info, current):
                raise ValidationError(
                    "The external registration index changed before lookup"
                )
            conn.execute("PRAGMA trusted_schema = OFF")
            with conn:
                if write:
                    conn.execute("BEGIN IMMEDIATE")
                app_id = conn.execute("PRAGMA application_id").fetchone()[0]
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                if write and app_id == 0 and version == 0:
                    if (
                        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
                        is not None
                    ):
                        raise ValidationError(
                            "The designated registration file belongs to another application"
                        )
                    for _, sql in _SCHEMA.values():
                        conn.execute(sql)
                    conn.execute(f"PRAGMA application_id = {_APPLICATION_ID}")
                    conn.execute("PRAGMA user_version = 1")
                elif (app_id, version) != (_APPLICATION_ID, 1):
                    raise ValidationError("Unsupported external registration index")
                else:
                    schema = conn.execute("SELECT name, type, sql FROM sqlite_schema")
                    if {name: (kind, sql) for name, kind, sql in schema} != _SCHEMA:
                        raise ValidationError(
                            "The external registration index schema is unsupported"
                        )
                yield conn

    def _record(
        self,
        root: Path,
        paths: Iterable[tuple[str, Content | None, tuple[ChecksumEvidence, ...]]],
        visibility: Visibility,
    ) -> tuple[LocatedContent, ...]:
        if not isinstance(visibility, Visibility):
            raise ValidationError("Invalid external registration visibility")
        root = root.absolute()
        with directory_fd(root):
            pass
        records: dict[str, _Registration] = {}
        index_files = self._index_files()
        for path, expected, checksums in paths:
            path = relative_path(path)
            if (root / path) in index_files:
                raise ValidationError("The registration index cannot register itself")
            content, identity, observed = _measure(
                root, path, (item.algorithm for item in checksums)
            )
            if expected is not None and content != expected:
                raise ValidationError(
                    "The registered file differs from its inventory Content"
                )
            observed["sha256"] = content.sha256
            if any(observed[item.algorithm] != item.checksum for item in checksums):
                raise ValidationError(
                    "The registered file differs from its declared checksum"
                )
            if path in records and records[path].identity != identity:
                raise ValidationError("The registered file changed during registration")
            records[path] = _Registration(root, path, content, identity, visibility)
        if not records:
            return ()
        ordered = tuple(records[path] for path in sorted(records))
        if any(scoped_identity(row.root, row.path) != row.identity for row in ordered):
            raise ValidationError(
                "A file changed before the registration batch could be published"
            )
        with self._connect(write=True) as conn:
            conn.executemany(
                """INSERT INTO files
                (root, path, absolute_path, sha256, size, identity, visibility) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(root, path) DO UPDATE SET absolute_path=excluded.absolute_path,
                    sha256=excluded.sha256, size=excluded.size, identity=excluded.identity,
                    visibility=excluded.visibility""",
                (
                    (
                        str(row.root),
                        row.path,
                        str(row.absolute_path),
                        row.content.sha256,
                        row.content.size,
                        canonicalize(row.identity.to_json()),
                        row.visibility.value,
                    )
                    for row in ordered
                ),
            )
        return tuple(row.location(LookupStatus.VERIFIED_RECORD) for row in ordered)

    def register(self, request: RegistrationRequest) -> tuple[LocatedContent, ...]:
        canonical = inventory_from_entries(request.inventory.entries)
        if canonical.inventory_id != request.inventory.inventory_id:
            raise ValidationError(
                "The registration inventory digest does not match its entries"
            )
        return self._record(
            request.root,
            ((entry.path, entry.content, ()) for entry in canonical.entries),
            request.visibility,
        )

    def register_paths(
        self,
        root: Path,
        paths: tuple[str, ...] = (),
        *,
        visibility: Visibility = Visibility.PROJECT_PRIVATE,
    ) -> tuple[LocatedContent, ...]:
        selected = scoped_files(InventoryRequest(root, paths))
        if not paths:
            resolved = root.absolute()
            index_files = self._index_files()
            selected = tuple(
                path for path in selected if resolved / path not in index_files
            )
        return self._record(root, ((path, None, ()) for path in selected), visibility)

    def register_file_list(
        self,
        root: Path,
        file_list: Path,
        *,
        visibility: Visibility = Visibility.PROJECT_PRIVATE,
    ) -> tuple[LocatedContent, ...]:
        """Register relative file names from a UTF-8, one-path-per-line list."""
        paths = tuple(
            line for line in file_list.read_text(encoding="utf-8").splitlines() if line
        )
        return self._record(root, ((path, None, ()) for path in paths), visibility)

    def register_checksums(
        self,
        root: Path,
        checksum_path: Path,
        *,
        visibility: Visibility = Visibility.PROJECT_PRIVATE,
    ) -> tuple[LocatedContent, ...]:
        """Verify GNU or tagged checksum records and independently measure SHA-256."""
        checksums: dict[str, list[ChecksumEvidence]] = {}
        for line in checksum_path.read_text(encoding="utf-8").splitlines():
            if not line or line.startswith("#"):
                continue
            if match := _CHECKSUM_LINE.fullmatch(line):
                checksum, path = match.groups()
                algorithm = _CHECKSUM_ALGORITHMS.get(len(checksum), "")
            elif match := _TAGGED_CHECKSUM_LINE.fullmatch(line):
                algorithm, path, checksum = match.groups()
            else:
                raise ValidationError("Invalid checksum list record")
            evidence = ChecksumEvidence(
                algorithm.lower(), checksum.lower(), EvidenceBasis.USER_EXPECTATION
            )
            checksums.setdefault(relative_path(path), []).append(evidence)
        return self._record(
            root,
            ((path, None, tuple(values)) for path, values in checksums.items()),
            visibility,
        )

    def register_metadata(
        self,
        root: Path,
        metadata: AdoptionBatch,
        *,
        visibility: Visibility = Visibility.PROJECT_PRIVATE,
    ) -> tuple[LocatedContent, ...]:
        """Register files named by an adoption adapter using its declared file checksums."""
        return self._record(
            root,
            ((item.path, None, item.declared_checksums) for item in metadata.entries),
            visibility,
        )

    @staticmethod
    def _lookup(
        conn: sqlite3.Connection, content: Content
    ) -> tuple[LocatedContent, ...]:
        locations = []
        for row in conn.execute(
            f"SELECT {_COLUMNS} FROM files WHERE sha256=? AND size=? ORDER BY absolute_path, root, path",
            (content.sha256, content.size),
        ):
            registration = _Registration.from_row(row)
            try:
                identity = scoped_identity(registration.root, registration.path)
            except FileNotFoundError:
                status = LookupStatus.MISSING
            except OSError:
                status = LookupStatus.UNAVAILABLE
            else:
                if int(identity.size) != content.size:
                    status = LookupStatus.UNAVAILABLE
                elif identity == registration.identity:
                    status = LookupStatus.VERIFIED_RECORD
                else:
                    status = LookupStatus.NEEDS_VERIFICATION
            locations.append(registration.location(status))
        return tuple(locations)

    def find(self, queries: tuple[StoreQuery, ...]) -> tuple[StoreLookup, ...]:
        matched = tuple((query, query_content(query)) for query in queries)
        found: dict[Content, tuple[LocatedContent, ...]] = {}
        diagnostics: tuple[Diagnostic, ...] = ()
        if any(content is not None for _, content in matched):
            try:
                with self._connect() as conn:
                    for _, content in matched:
                        if content is not None and content not in found:
                            found[content] = self._lookup(conn, content)
            except FileNotFoundError:
                pass
            except (OSError, TypeError, ValueError, sqlite3.Error):
                found.clear()
                diagnostics = (
                    Diagnostic(
                        ErrorCode.IO_ERROR,
                        "The external registration index could not be read.",
                    ),
                )
        return tuple(
            StoreLookup(query.key, found.get(content, ()), diagnostics)
            for query, content in matched
        )

    def verify(
        self, location: LocatedContent, *, expected: Content
    ) -> FileVerification:
        try:
            if location.tier is StorageTier.REGISTERED and location.content == expected:
                with self._connect() as conn:
                    rows = conn.execute(
                        f"SELECT {_COLUMNS} FROM files WHERE absolute_path=? AND sha256=? AND size=?",
                        (str(location.path), expected.sha256, expected.size),
                    )
                    for row in rows:
                        record = _Registration.from_row(row)
                        if record.location(location.status) == location:
                            return verify_scoped_file(
                                record.root, record.path, expected=expected
                            )
        except (OSError, TypeError, ValueError, sqlite3.Error):
            pass
        return FileVerification(
            expected,
            Availability.UNKNOWN,
            Verification.UNKNOWN,
            diagnostics=(
                Diagnostic(
                    ErrorCode.SOURCE_UNVERIFIED,
                    "The requested external registration could not be resolved.",
                ),
            ),
        )
