import hashlib
import os
import sqlite3
import stat
from contextlib import closing
from dataclasses import replace

import pytest

from mona.contracts.sources import (
    AdoptionBatch,
    AdoptionEntry,
    AdoptionRelation,
    ChecksumEvidence,
    DistributionEvidence,
    EvidenceBasis,
)
from mona.contracts.storage import (
    InventoryRequest,
    LookupStatus,
    RegistrationRequest,
    StoreQuery,
)
from mona.core.canonical import ValidationError
from mona.core.models import Content
from mona.core.state import Availability, Verification
from mona.storage import external
from mona.storage.external import ExternalRegistry
from mona.storage.inventory import generate_inventory


def test_register_external_inputs_in_place(tmp_path):
    root = tmp_path / "data"
    (root / "reads").mkdir(parents=True)
    data = {
        "one": b"first",
        "reads/a.fastq": b"second",
        "reads/b.fastq": b"third",
        "with space": b"fourth",
    }
    for path, value in data.items():
        (root / path).write_bytes(value)
    before = {path: (root / path).stat() for path in data}
    registry = ExternalRegistry(tmp_path / "private" / "registered.sqlite3")
    assert registry.register_paths(root, ("one",))[0].path == root / "one"
    assert len(registry.register_paths(root, ("reads",))) == 2
    file_list = tmp_path / "files.txt"
    file_list.write_text("with space\none\n", encoding="utf-8")
    assert len(registry.register_file_list(root, file_list)) == 2
    checksum_list = tmp_path / "checksums.txt"
    md5 = hashlib.md5(data["one"], usedforsecurity=False).hexdigest()
    sha256 = hashlib.sha256(data["with space"]).hexdigest()
    checksum_list.write_text(
        f"{sha256} *with space\nMD5 (one) = {md5}\n", encoding="utf-8"
    )
    assert len(registry.register_checksums(root, checksum_list)) == 2
    metadata = AdoptionBatch(
        (
            AdoptionEntry(
                "one",
                AdoptionRelation.DISTRIBUTION_MATCH,
                declared_checksums=(
                    ChecksumEvidence("md5", md5, EvidenceBasis.HISTORICAL_RECORD),
                ),
            ),
        )
    )
    assert registry.register_metadata(root, metadata)[0].content == Content.from_bytes(
        data["one"]
    )
    inventory = generate_inventory(InventoryRequest(root))
    assert len(registry.register(RegistrationRequest(root, inventory))) == 4
    assert stat.S_IMODE(registry.index_path.stat().st_mode) == 0o600
    assert sorted(
        path.as_posix() for path in root.rglob("*") if path.is_file()
    ) == sorted((root / path).as_posix() for path in data)
    for path, old in before.items():
        current = (root / path).stat()
        assert (current.st_ino, current.st_nlink, current.st_mtime_ns) == (
            old.st_ino,
            old.st_nlink,
            old.st_mtime_ns,
        )


def test_registration_rejects_wrong_checksum_and_inventory_without_partial_publication(
    tmp_path,
):
    root = tmp_path / "data"
    root.mkdir()
    (root / "a").write_bytes(b"a")
    (root / "b").write_bytes(b"b")
    registry = ExternalRegistry(tmp_path / "registered.sqlite3")
    checksum_file = tmp_path / "checksums.txt"
    checksum_file.write_text(
        f"{hashlib.sha256(b'a').hexdigest()}  a\n{'0' * 64}  b\n", encoding="utf-8"
    )
    with pytest.raises(ValidationError, match="declared checksum"):
        registry.register_checksums(root, checksum_file)
    assert not registry.index_path.exists()
    inventory = generate_inventory(InventoryRequest(root))
    with pytest.raises(ValidationError, match="digest"):
        registry.register(
            RegistrationRequest(root, replace(inventory, inventory_id="invalid"))
        )
    (root / "b").write_bytes(b"changed")
    with pytest.raises(ValidationError, match="inventory Content"):
        registry.register(RegistrationRequest(root, inventory))
    assert not registry.index_path.exists()


def test_same_size_modified_external_file_has_no_stale_verification(tmp_path):
    original = tmp_path / "reads.fastq"
    original.write_bytes(b"original")
    initially = original.stat()
    content = Content.from_bytes(b"original")
    registry = ExternalRegistry(tmp_path / "registry.db")
    registry.register_paths(tmp_path, (original.name,))
    query = (StoreQuery("reads", content),)
    (initial,) = registry.find(query)[0].locations
    assert initial.status is LookupStatus.VERIFIED_RECORD
    original.write_bytes(b"modified")
    os.utime(original, ns=(initially.st_atime_ns, initially.st_mtime_ns))
    reopened = ExternalRegistry(registry.index_path)
    (stale,) = reopened.find(query)[0].locations
    assert stale.status is LookupStatus.NEEDS_VERIFICATION
    result = reopened.verify(stale, expected=content)
    assert result.verification is Verification.MISMATCH
    assert result.measured == Content.from_bytes(b"modified")
    original.unlink()
    original.symlink_to(tmp_path / "outside")
    (substituted,) = reopened.find(query)[0].locations
    assert substituted.status is LookupStatus.UNAVAILABLE
    assert (
        reopened.verify(substituted, expected=content).availability
        is Availability.CONFLICT
    )


def test_external_lookup_reads_only_distinct_requested_records(tmp_path, monkeypatch):
    root = tmp_path / "records"
    root.mkdir()
    for number in range(1024):
        (root / str(number)).write_bytes(f"{number}".encode())
    registry = ExternalRegistry(tmp_path / "registration.db")
    assert len(registry.register_paths(root)) == 1024
    scans = []
    actual = external.scoped_identity

    def record_stat(folder, path):
        scans.append(path)
        return actual(folder, path)

    def forbidden(*args, **kwargs):
        pytest.fail("A normal indexed lookup walked a directory or read a Content body")

    monkeypatch.setattr(external, "scoped_identity", record_stat)
    monkeypatch.setattr(external, "_measure", forbidden)
    monkeypatch.setattr(external.os, "scandir", forbidden)
    pin = Content.from_bytes(b"500")
    current = ChecksumEvidence("sha256", pin.sha256, EvidenceBasis.CURRENT_UPSTREAM)
    historical = replace(current, basis=EvidenceBasis.HISTORICAL_RECORD)
    lookups = registry.find(
        (
            StoreQuery("fixed", pin),
            StoreQuery(
                "current",
                evidence=DistributionEvidence(size=pin.size, checksums=(current,)),
            ),
            StoreQuery(
                "historical",
                evidence=DistributionEvidence(size=pin.size, checksums=(historical,)),
            ),
            StoreQuery("wrong-size", Content(pin.sha256, pin.size + 1)),
        )
    )
    assert lookups[0].locations == lookups[1].locations
    assert not lookups[2].locations and not lookups[3].locations
    assert scans == ["500"]
    with closing(sqlite3.connect(registry.index_path)) as conn:
        plan = conn.execute(
            "EXPLAIN QUERY PLAN SELECT path FROM files WHERE sha256=? AND size=?",
            (pin.sha256, pin.size),
        ).fetchall()
    assert "SEARCH" in plan[0][3] and "files_content" in plan[0][3]


def test_external_rejects_disguised_registration_roots_and_index_paths(
    tmp_path, monkeypatch
):
    root = tmp_path / "real" / "data"
    root.mkdir(parents=True)
    (root / "file").write_bytes(b"data")
    alias = tmp_path / "alias"
    alias.symlink_to(root.parent, target_is_directory=True)
    registry = ExternalRegistry(tmp_path / "registry.sqlite3")
    with pytest.raises(OSError):
        registry.register_paths(alias / "data", ("file",))
    redirected = ExternalRegistry(alias / "database" / "registry.sqlite3")
    with pytest.raises(OSError):
        redirected.register_paths(root, ("file",))
    assert not (root.parent / "database").exists()
    registry.register_paths(root, ("file",))
    with closing(sqlite3.connect(registry.index_path)) as conn, conn:
        conn.execute("UPDATE files SET root=?", (str(root / ".." / "data"),))

    def forbidden(*args, **kwargs):
        pytest.fail("An external index lookup used a noncanonical root")

    monkeypatch.setattr(external, "scoped_identity", forbidden)
    (lookup,) = registry.find((StoreQuery("file", Content.from_bytes(b"data")),))
    assert not lookup.locations and lookup.diagnostics
