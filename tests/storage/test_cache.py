"""Private CAS reuse, integrity, isolation, and maintenance."""

import errno
import hashlib
import os
import shutil

import pytest

from mona.contracts.diagnostics import ErrorCode, OperationError
from mona.contracts.sources import ChecksumEvidence, DistributionEvidence, EvidenceBasis
from mona.contracts.storage import (
    Cache,
    LocatedContent,
    LookupStatus,
    StorageTier,
    StoreQuery,
)
from mona.core.models import Content, Source
from mona.core.state import Availability, Verification
from mona.storage.cache import PrivateCache, distribution_lock_key, expected_content

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX descriptor-relative cache")


def _put(cache: PrivateCache, data: bytes, query: StoreQuery | None = None) -> LocatedContent:
    content = Content.from_bytes(data)
    with cache.writer(query or StoreQuery("write", content)) as writer:
        assert writer.existing is None
        writer.staging_path.write_bytes(data)
        return writer.commit(content)


def test_cross_project_cross_source_reuse_without_second_transfer(tmp_path):
    cache_root = tmp_path / "cache"
    first_project, second_project = tmp_path / "first", tmp_path / "second"
    first_project.mkdir()
    second_project.mkdir()
    first_cache, second_cache = PrivateCache(cache_root), PrivateCache(cache_root)
    assert isinstance(first_cache, Cache)
    payload = b"shared bytes"
    content = Content.from_bytes(payload)
    first = StoreQuery("first", content, Source("url", url="https://one.example/archive"))
    second = StoreQuery("second", content, Source("url", url="https://two.example/data"))
    transferred = []
    for cache, root, request, destination in [
        (first_cache, first_project, first, "one.bin"),
        (second_cache, second_project, second, "renamed.bin"),
    ]:
        with cache.writer(request) as writer:
            if writer.existing is None:
                transferred.append(len(payload))
                writer.staging_path.write_bytes(payload)
            location = writer.commit(content)
            shutil.copyfile(location.path, root / destination)
    assert transferred == [len(payload)]
    assert cache_root.joinpath("objects", "sha256", content.sha256[:2], content.sha256).is_file()
    assert first_cache.usage().entries == 1
    assert first_cache.usage().logical_bytes == len(payload)
    assert first_project.joinpath("one.bin").read_bytes() == second_project.joinpath("renamed.bin").read_bytes()


def test_equal_size_cache_corruption_is_isolated_and_can_be_replaced(tmp_path):
    cache = PrivateCache(tmp_path / "cache")
    original = _put(cache, b"original")
    content = original.content
    query = StoreQuery("verify", content)
    assert cache.find((query,))[0].locations[0].status is LookupStatus.VERIFIED_RECORD
    recorded_time = original.path.stat()
    original.path.write_bytes(b"modified")
    os.utime(original.path, ns=(recorded_time.st_atime_ns, recorded_time.st_mtime_ns))
    assert cache.find((query,))[0].locations[0].status is LookupStatus.NEEDS_VERIFICATION

    result = cache.verify((content,))[0]
    assert result.verification is Verification.MISMATCH
    assert result.measured == Content.from_bytes(b"modified")
    assert result.diagnostics[0].code is ErrorCode.CACHE_CORRUPT
    assert not original.path.exists()
    assert not cache.find((query,))[0].locations
    assert [item.read_bytes() for item in (cache.root / "quarantine").iterdir()] == [b"modified"]
    assert _put(cache, b"original").path == original.path
    assert cache.verify((content,))[0].verification is Verification.VERIFIED


def test_wrong_size_expectation_does_not_quarantine_valid_sha256(tmp_path):
    cache = PrivateCache(tmp_path / "cache")
    location = _put(cache, b"canonical")
    impossible = Content(location.content.sha256, location.content.size + 1)
    assert cache.verify((impossible,))[0].verification is Verification.MISMATCH
    assert location.path.read_bytes() == b"canonical"
    assert cache.verify((location.content,))[0].verification is Verification.VERIFIED


def test_stage_never_exposed_until_verified_and_writer_cannot_commit_after_exit(tmp_path):
    cache = PrivateCache(tmp_path / "cache")
    content = Content.from_bytes(b"real")
    query = StoreQuery("data", content)
    with cache.writer(query) as writer:
        stage = writer.staging_path
        assert not stage.exists()
        stage.write_bytes(b"fake")
        assert not cache.object_path(content).exists()
        assert not cache.find((query,))[0].locations
        with pytest.raises(OperationError) as err:
            writer.commit(content)
        assert err.value.diagnostic.code is ErrorCode.CONTENT_MISMATCH
        assert cache.rebuild_index().entries == 0

    assert not stage.exists()
    with pytest.raises(OperationError) as err:
        writer.commit(content)
    assert err.value.diagnostic.code is ErrorCode.TRANSACTION_CONFLICT


def test_resume_staging_is_stable_and_remains_private(tmp_path):
    cache = PrivateCache(tmp_path / "cache")
    content = Content.from_bytes(b"prefix and suffix")
    query = StoreQuery("incomplete", content)
    with cache.writer(query) as writer:
        staged = writer.staging_path
        partial = staged.with_name("data.partial")
        partial.write_bytes(b"prefix")
    assert partial.is_file()
    assert not cache.find((query,))[0].locations
    assert not cache.object_path(content).exists()
    with cache.writer(query) as writer:
        assert writer.staging_path == staged
        writer.staging_path.write_bytes(partial.read_bytes() + b" and suffix")
        writer.commit(content)
    assert cache.verify((content,))[0].verification is Verification.VERIFIED


def test_relocation_disabled_read_only_and_index_rebuild(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    default = PrivateCache()
    assert default.root == tmp_path / "xdg" / "mona"
    assert default.usage().entries == 0
    assert not default.root.exists()

    old = PrivateCache(tmp_path / "old")
    location = _put(old, b"bytes")
    query = StoreQuery("bytes", location.content)
    moved = tmp_path / "new"
    old.root.rename(moved)
    reader = PrivateCache(moved, read_only=True)
    names = set(moved.rglob("*"))
    assert reader.find((query,))[0].locations[0].path == reader.object_path(location.content)
    assert reader.verify((location.content,))[0].verification is Verification.VERIFIED
    assert reader.usage().entries == 1
    assert not reader.plan_removal((location.content,)).items[0].safe
    for operation in (reader.rebuild_index, lambda: _put(reader, b"new")):
        with pytest.raises(OperationError) as err:
            operation()
        assert err.value.diagnostic.code is ErrorCode.PERMISSION_DENIED
    assert set(moved.rglob("*")) == names

    disabled = PrivateCache(moved, enabled=False)
    assert disabled.usage().entries == 0
    assert not disabled.find((query,))[0].locations
    assert disabled.verify((location.content,))[0].availability is Availability.MISSING
    with pytest.raises(OperationError):
        _put(disabled, b"new")

    shutil.rmtree(moved / "index")
    assert not reader.find((query,))[0].locations
    writer = PrivateCache(moved)
    assert writer.rebuild_index().entries == 1
    assert reader.find((query,))[0].locations[0].path == reader.object_path(location.content)


def test_read_only_verification_detects_corruption_without_writes(tmp_path):
    cache = PrivateCache(tmp_path / "cache")
    location = _put(cache, b"correct")
    reader = PrivateCache(cache.root, read_only=True)
    location.path.write_bytes(b"changed")
    assert reader.verify((location.content,))[0].verification is Verification.MISMATCH
    assert location.path.read_bytes() == b"changed"
    assert not (cache.root / "quarantine").exists()


def test_cache_does_not_follow_foreign_links_for_verification_or_commit(tmp_path):
    original = tmp_path / "researcher-owned"
    original.write_bytes(b"bytes")
    cache = PrivateCache(tmp_path / "cache")
    content = Content.from_bytes(b"bytes")
    query = StoreQuery("bytes", content)
    path = cache.object_path(content)
    path.parent.mkdir(parents=True)
    path.symlink_to(original)
    assert cache.verify((content,))[0].availability is Availability.CONFLICT
    assert not cache.find((query,))[0].locations
    assert cache.rebuild_index().entries == 0
    fake = LocatedContent(original, StorageTier.PRIVATE_CACHE, LookupStatus.NEEDS_VERIFICATION, content)
    assert cache.verify_location(fake, expected=content).diagnostics[0].code is ErrorCode.INVALID_PATH
    path.unlink()
    with cache.writer(query) as writer:
        os.link(original, writer.staging_path)
        with pytest.raises(OperationError) as err:
            writer.commit(content)
        assert err.value.diagnostic.code is ErrorCode.PATH_CONFLICT
    assert not path.exists()
    assert original.read_bytes() == b"bytes"
    assert original.stat().st_nlink == 1


def test_checksum_acquisition_requires_independent_current_evidence(tmp_path):
    cache = PrivateCache(tmp_path / "cache")
    source = Source("url", url="https://storage.example/file")
    payload = b"resolved bytes"
    md5 = hashlib.md5(payload, usedforsecurity=False).hexdigest()
    current = DistributionEvidence(len(payload), (ChecksumEvidence("md5", md5, EvidenceBasis.CURRENT_UPSTREAM),))
    query = StoreQuery("current", source=source, evidence=current)
    assert expected_content(query) is None
    assert distribution_lock_key(query) is not None
    location = _put(cache, payload, query)
    assert cache.find((query,))[0].locations == (location,)
    with cache.writer(query) as writer:
        assert writer.existing == location
    historical = DistributionEvidence(len(payload), (ChecksumEvidence("md5", md5, EvidenceBasis.HISTORICAL_RECORD),))
    for evidence in (None, historical, DistributionEvidence(immutable_version=True, current_version_confirmed=True)):
        unproven = StoreQuery("unpinned", source=source, evidence=evidence)
        assert not cache.find((unproven,))[0].locations
        assert distribution_lock_key(unproven) is None
    new_md5 = hashlib.md5(b"changed bytes!", usedforsecurity=False).hexdigest()
    updated = DistributionEvidence(len(payload), (ChecksumEvidence("md5", new_md5, EvidenceBasis.CURRENT_UPSTREAM),))
    assert not cache.find((StoreQuery("changed", source=source, evidence=updated),))[0].locations

    current_sha = DistributionEvidence(
        len(payload), (ChecksumEvidence("sha256", location.content.sha256, EvidenceBasis.CURRENT_UPSTREAM),)
    )
    from_other_source = StoreQuery(
        "other", source=Source("url", url="https://other.example/file"), evidence=current_sha
    )
    assert expected_content(from_other_source) == location.content
    assert cache.find((from_other_source,))[0].locations == (location,)


def test_versioned_member_reuse_requires_current_confirmation(tmp_path):
    cache = PrivateCache(tmp_path / "cache")
    source = Source("zenodo", accession="123", distribution="123-v1", member="data.txt")
    evidence = DistributionEvidence(immutable_version=True, current_version_confirmed=True)
    query = StoreQuery("versioned", source=source, evidence=evidence)
    location = _put(cache, b"fixed distribution", query)
    assert cache.find((query,))[0].locations == (location,)
    unconfirmed = StoreQuery("historic", source=source, evidence=DistributionEvidence(immutable_version=True))
    assert not cache.find((unconfirmed,))[0].locations
    other_member = Source("zenodo", accession="123", distribution="123-v1", member="other.txt")
    assert not cache.find((StoreQuery("different", source=other_member, evidence=evidence),))[0].locations


def test_cache_gc_protects_unknown_references_and_revalidates_complete_batch(tmp_path):
    root = tmp_path / "cache"
    first = _put(PrivateCache(root), b"first")
    second = _put(PrivateCache(root), b"second")
    protected = _put(PrivateCache(root), b"last copy")
    prior = (first.content, second.content)
    assert all(not item.safe for item in PrivateCache(root).plan_removal(prior).items)

    references = set()
    original = tmp_path / "external-original"
    original.write_bytes(b"first")
    other_project = tmp_path / "another-project"
    other_project.mkdir()
    placement = other_project / "analysis-data"
    placement.write_bytes(b"second")
    recoverable = {first.content: (original,), second.content: (placement,)}
    cache = PrivateCache(
        root,
        active_references=lambda content: content in references,
        recovery_paths=lambda content: recoverable.get(content, ()),
    )
    blocked = cache.plan_removal((protected.content,))
    assert blocked.items[0].diagnostics[0].code is ErrorCode.LAST_KNOWN_COPY
    plan = cache.plan_removal(prior)
    assert all(item.safe for item in plan.items)

    references.add(second.content)
    with pytest.raises(OperationError) as err:
        cache.remove(plan)
    assert err.value.diagnostic.code is ErrorCode.OWNERSHIP_UNKNOWN
    assert first.path.is_file() and second.path.is_file()

    references.clear()
    placement.write_bytes(b"broken")
    with pytest.raises(OperationError) as err:
        cache.remove(plan)
    assert err.value.diagnostic.code is ErrorCode.LAST_KNOWN_COPY
    assert first.path.is_file() and second.path.is_file()

    placement.write_bytes(b"second")
    active_link = other_project / "linked-data"
    os.link(second.path, active_link)
    with pytest.raises(OperationError) as err:
        cache.remove(plan)
    assert err.value.diagnostic.code is ErrorCode.OWNERSHIP_UNKNOWN
    assert active_link.read_bytes() == b"second"
    active_link.unlink()

    stats = cache.remove(plan)
    assert stats.entries == 1
    assert not first.path.exists() and not second.path.exists()
    assert original.read_bytes() == b"first"
    assert placement.read_bytes() == b"second"
    assert protected.path.read_bytes() == b"last copy"


def test_cache_gc_does_not_count_another_name_inside_cache_as_recovery(tmp_path):
    cache_root = tmp_path / "cache"
    location = _put(PrivateCache(cache_root), b"bytes")
    internal = cache_root / "unmanaged-file"
    internal.write_bytes(b"bytes")
    shortcut = tmp_path / "link-into-cache"
    shortcut.symlink_to(location.path)
    cache = PrivateCache(
        cache_root, active_references=lambda _content: False, recovery_paths=lambda _content: (internal, shortcut)
    )
    plan = cache.plan_removal((location.content,))
    assert not plan.items[0].safe
    assert plan.items[0].diagnostics[0].code is ErrorCode.LAST_KNOWN_COPY
    assert location.path.read_bytes() == internal.read_bytes()


def test_writer_does_not_allow_replacing_its_staging_path_with_an_original(tmp_path):
    cache = PrivateCache(tmp_path / "cache")
    original = tmp_path / "original"
    original.write_bytes(b"verified bytes")
    content = Content.from_bytes(original.read_bytes())
    with cache.writer(StoreQuery("private stage", content)) as writer, pytest.raises(AttributeError):
        writer.staging_path = original
    assert original.read_bytes() == b"verified bytes"
    assert not cache.object_path(content).exists()


def test_removal_rejects_recovery_paths_within_the_removal_batch(tmp_path):
    cache_root = tmp_path / "cache"
    alpha = _put(PrivateCache(cache_root), b"alpha")
    beta = _put(PrivateCache(cache_root), b"beta")
    # Every path offered as a recovery basis belongs to the cache being cleaned.
    # Even an independently copied file beneath this root cannot justify removal.
    known = {alpha.content: (beta.path, alpha.path), beta.content: (alpha.path, beta.path)}
    cache = PrivateCache(
        cache_root, active_references=lambda _content: False, recovery_paths=known.get
    )
    plan = cache.plan_removal((alpha.content, beta.content))
    assert all(not item.safe for item in plan.items)
    with pytest.raises(OperationError):
        cache.remove(plan)
    assert alpha.path.read_bytes() == b"alpha"
    assert beta.path.read_bytes() == b"beta"


def test_read_only_recovery_guard_opens_existing_lock_without_writes(tmp_path):
    cache = PrivateCache(tmp_path / "cache")
    reader = PrivateCache(cache.root, read_only=True)
    with reader.protect_recovery() as guarded:
        assert not guarded
    assert not cache.root.exists()

    location = _put(cache, b"reuse")
    guard = cache.root / "locks" / "maintenance"
    guard.chmod(0o400)
    files = set(cache.root.rglob("*"))
    with reader.protect_recovery() as guarded:
        assert guarded
        result = reader.verify_location(location, expected=location.content, quarantine=False)
        assert result.verification is Verification.VERIFIED
    assert set(cache.root.rglob("*")) == files


def test_gc_keeps_foreign_replacement_during_isolation(tmp_path, monkeypatch):
    root = tmp_path / "cache"
    alpha = _put(PrivateCache(root), b"alpha")
    beta = _put(PrivateCache(root), b"beta")
    alpha_recovery = tmp_path / "alpha-copy"
    alpha_recovery.write_bytes(b"alpha")
    beta_recovery = tmp_path / "beta-copy"
    beta_recovery.write_bytes(b"beta")
    known = {alpha.content: (alpha_recovery,), beta.content: (beta_recovery,)}
    cache = PrivateCache(root, active_references=lambda _content: False, recovery_paths=known.get)
    plan = cache.plan_removal((alpha.content, beta.content))
    assert all(item.safe for item in plan.items)
    rename = os.rename
    original_beta = beta.path.with_name("original-name")
    foreign = tmp_path / "foreign"
    foreign.write_bytes(b"external file")

    def replace_before_rename(source, destination, **kwargs):
        if source == beta.path.name:
            rename(beta.path, original_beta)
            rename(foreign, beta.path)
        rename(source, destination, **kwargs)

    monkeypatch.setattr("mona.storage.cache.os.rename", replace_before_rename)
    with pytest.raises(OperationError) as err:
        cache.remove(plan)
    assert err.value.diagnostic.code is ErrorCode.PATH_CONFLICT
    assert alpha.path.read_bytes() == b"alpha"
    assert beta.path.read_bytes() == b"external file"
    assert original_beta.read_bytes() == b"beta"


def test_cache_publication_cleanup_leaves_a_foreign_replacement(tmp_path, monkeypatch):
    cache = PrivateCache(tmp_path / "cache")
    payload = b"verified"
    content = Content.from_bytes(payload)
    destination = cache.object_path(content)
    original = tmp_path / "foreign"
    original.write_bytes(b"unrelated bytes")
    link = os.link
    replace = os.replace

    def replace_after_link(source, target, **kwargs):
        link(source, target, **kwargs)
        if target == content.sha256:
            replace(original, destination)

    with cache.writer(StoreQuery("publish", content)) as writer:
        writer.staging_path.write_bytes(payload)
        monkeypatch.setattr("mona.storage.cache.os.link", replace_after_link)
        with pytest.raises(OperationError) as err:
            writer.commit(content)
        assert err.value.diagnostic.code is ErrorCode.CONTENT_MISMATCH
    assert destination.read_bytes() == b"unrelated bytes"
    assert not cache.find((StoreQuery("after", content),))[0].locations


def test_cache_writer_reports_a_unsafe_staging_directory(tmp_path):
    cache = PrivateCache(tmp_path / "cache")
    exterior = tmp_path / "outside"
    exterior.mkdir()
    cache.root.mkdir()
    (cache.root / "staging").symlink_to(exterior, target_is_directory=True)
    with pytest.raises(OperationError) as err:
        _put(cache, b"verified")
    assert err.value.diagnostic.code is ErrorCode.PATH_CONFLICT
    assert not tuple(exterior.iterdir())


def test_initial_maintenance_guard_closes_after_directory_fsync_failure(tmp_path, monkeypatch):
    cache = PrivateCache(tmp_path / "cache")
    lock_directory = cache.root / "locks"
    lock_directory.mkdir(parents=True)
    open_file = os.open
    guard_fds = []

    def track_guard(path, *args, **kwargs):
        fd = open_file(path, *args, **kwargs)
        if path == "maintenance":
            guard_fds.append(fd)
        return fd

    def fail_sync(fd):
        assert os.path.samestat(os.fstat(fd), lock_directory.stat())
        raise OSError(errno.EIO, "Injected guard directory flush failure")

    with monkeypatch.context() as patch:
        patch.setattr("mona.storage.cache.os.open", track_guard)
        patch.setattr("mona.storage.cache.os.fsync", fail_sync)
        with pytest.raises(OperationError) as err:
            _put(cache, b"bytes")
        assert err.value.diagnostic.code is ErrorCode.IO_ERROR
        fd, = guard_fds
        with pytest.raises(OSError) as closed:
            os.fstat(fd)
        assert closed.value.errno == errno.EBADF

    location = _put(cache, b"bytes")
    assert cache.verify((location.content,))[0].verification is Verification.VERIFIED


def test_bsd_distribution_key_and_writer_reject_a_stale_cached_acquisition(tmp_path):
    from mona.core.models import BsdChecksum
    from mona.storage.cache import _write_record

    cache = PrivateCache(tmp_path / "cache")
    original = Content.from_bytes(b"A")
    current = Content.from_bytes(b"B")
    source = Source("ensembl", "GCA_123456789.1", "dna", "reference.fa")

    def request(checksum, blocks=1):
        evidence = DistributionEvidence(
            bsd_checksum=BsdChecksum(checksum, blocks), immutable_version="116", current_version_confirmed=True,
        )
        return StoreQuery("reference", source=source, evidence=evidence)

    prior, now, different_blocks = request(65), request(66), request(66, 2)
    keys = tuple(distribution_lock_key(query) for query in (prior, now, different_blocks))
    assert None not in keys and len(set(keys)) == 3
    with cache.writer(prior) as writer:
        writer.staging_path.write_bytes(b"A")
        writer.commit(original)
    assert not cache.find((now,))[0].locations
    # A stale hint may survive independently of the content-addressed object.
    # A strict hit must still validate the current request.
    _write_record(cache._acquisition(keys[1]), original.to_dict())
    with cache.writer(now) as writer:
        assert writer.existing is None
        writer.staging_path.write_bytes(b"A")
        with pytest.raises(OperationError) as mismatch:
            writer.commit(original)
        assert mismatch.value.diagnostic.code is ErrorCode.CONTENT_MISMATCH
        writer.staging_path.write_bytes(b"B")
        assert writer.commit(current).content == current
    with cache.writer(now) as writer:
        assert writer.existing.content == current
    with cache.writer(StoreQuery("old-pinned", content=original)) as writer:
        assert writer.existing.content == original
