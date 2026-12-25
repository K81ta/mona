from __future__ import annotations

import hashlib
import os
import shutil
import struct
import subprocess
import zlib
from io import BytesIO

import pytest

from mona.core.canonical import ValidationError
from mona.resolution.git_objects import GitObjectReader

GIT = shutil.which("git")


def _git(repo, *args, input_data=None):
    return subprocess.run(
        [GIT, "-C", str(repo), *args], input=input_data, check=True, capture_output=True,
        env={**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
    ).stdout


def _repository(tmp_path, *, format_="sha1"):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "--initial-branch=main", f"--object-format={format_}")
    _git(repo, "config", "user.name", "Dataset Maintainer")
    _git(repo, "config", "user.email", "maintainer@example.org")
    return repo


def _oid(kind, data, object_format="sha1"):
    return hashlib.new(object_format, f"{kind} {len(data)}\0".encode() + data, usedforsecurity=False).hexdigest()


def _package(*rows, object_format="sha1"):
    body = b"PACK" + struct.pack(">II", 2, len(rows)) + b"".join(rows)
    return body + hashlib.new(object_format, body, usedforsecurity=False).digest()


def _pack_row(code, data, prefix=b""):
    size = len(data)
    current = (code << 4) | (size & 15)
    size >>= 4
    packed = bytearray()
    while size:
        packed.append(current | 0x80)
        current = size & 127
        size >>= 7
    packed.append(current)
    return bytes(packed) + prefix + zlib.compress(data)


def _small_delta(base, target):
    assert 0 < len(base) < 128 and 0 < len(target) < 128
    return bytes([len(base), len(target), len(target)]) + target


@pytest.mark.skipif(GIT is None, reason="Git is required only to generate fixtures")
@pytest.mark.parametrize("format_", ["sha1", "sha256"])
def test_regular_packed_and_linked_worktrees_resolve_the_same_git_objects(tmp_path, format_):
    repo = _repository(tmp_path, format_=format_)
    path = repo / "inputs.mona.json"
    path.write_bytes(b"definition A")
    _git(repo, "add", path.name)
    _git(repo, "commit", "-m", "Create input definition")
    commit = _git(repo, "rev-parse", "HEAD").decode().strip()
    blob = _git(repo, "rev-parse", f"HEAD:{path.name}").decode().strip()
    _git(repo, "tag", "-a", "stable", "-m", "Release selected definition")

    reader = GitObjectReader(repo)
    assert reader.object_format == format_
    assert reader.resolve_ref("HEAD") == reader.resolve_ref("refs/heads/main") == commit
    tag = reader.resolve_ref("refs/tags/stable")
    assert reader.read(tag)[0] == "tag"
    assert reader.read(commit)[0] == "commit"
    assert reader.read(blob) == ("blob", b"definition A")
    assert reader.resolve_ref("refs/heads/missing") is None
    with pytest.raises(KeyError):
        reader.read("f" * len(blob))
    with pytest.raises(ValidationError, match="identifier"):
        reader.read("1")

    _git(repo, "pack-refs", "--all")
    _git(repo, "gc", "--prune=now")
    assert not (repo / ".git" / "objects" / blob[:2] / blob[2:]).exists()
    packed = GitObjectReader(repo)
    assert packed.resolve_ref("HEAD") == commit
    assert packed.resolve_ref("refs/tags/stable") == tag
    assert packed.read(blob) == ("blob", b"definition A")
    linked = tmp_path / "linked"
    _git(repo, "worktree", "add", "--detach", str(linked), commit)
    copied = GitObjectReader(linked)
    assert copied.resolve_ref("HEAD") == commit
    assert copied.resolve_ref("refs/tags/stable") == tag
    assert copied.read(blob) == packed.read(blob)
    assert GitObjectReader(repo / ".git").read(blob) == packed.read(blob)


@pytest.mark.skipif(GIT is None, reason="Git is required only to generate fixtures")
def test_local_packed_delta_and_unrelated_large_blob_with_real_git(tmp_path):
    repo = _repository(tmp_path)
    first = (b"shared repeated data in the Git definition\n" * 1000) + b"first line\n"
    second = first.replace(b"first line", b"second line")
    path = repo / "inputs.mona.json"
    path.write_bytes(first)
    (repo / "unrelated.bin").write_bytes(os.urandom(64 * 1024))
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "Save old definition")
    old_oid = _git(repo, "rev-parse", f"HEAD:{path.name}").decode().strip()
    path.write_bytes(second)
    _git(repo, "add", path.name)
    _git(repo, "commit", "-m", "Save new definition")
    new_oid = _git(repo, "rev-parse", f"HEAD:{path.name}").decode().strip()
    _git(repo, "repack", "-adf", "--depth=24", "--window=24")
    pack_index, = (repo / ".git" / "objects" / "pack").glob("*.idx")
    packed = _git(repo, "verify-pack", "-v", str(pack_index)).decode().splitlines()
    assert any(row.startswith((old_oid, new_oid)) and len(row.split()) == 7 for row in packed)
    reader = GitObjectReader(repo)
    assert reader.read(old_oid) == ("blob", first)
    assert reader.read(new_oid) == ("blob", second)


@pytest.mark.parametrize("format_", ["sha1", "sha256"])
def test_remote_filter_accepts_pack_with_offset_and_forward_reference_deltas(format_):
    commit, base, copy, forward = b"commit", b"tree base", b"ofs derived", b"ref derived"
    commit_row = _pack_row(1, commit)
    base_row = _pack_row(2, base)
    offset_row = _pack_row(6, _small_delta(base, copy), bytes([len(base_row)]))
    base_oid = _oid("tree", base, format_)
    reference_row = _pack_row(7, _small_delta(base, forward), bytes.fromhex(base_oid))
    wanted = _oid("commit", commit, format_)
    pack = _package(commit_row, reference_row, base_row, offset_row, object_format=format_)
    reader = GitObjectReader.empty(format_)
    reader.add_pack(BytesIO(pack), allowed_types=frozenset({"commit", "tree"}), wanted=wanted)
    assert reader.read(wanted) == ("commit", commit)
    assert reader.read(base_oid) == ("tree", base)
    assert reader.read(_oid("tree", copy, format_)) == ("tree", copy)
    assert reader.read(_oid("tree", forward, format_)) == ("tree", forward)
    blob = b"selected document"
    blob_oid = _oid("blob", blob, format_)
    reader.add_pack(
        BytesIO(_package(_pack_row(3, blob), object_format=format_)),
        allowed_types=frozenset({"blob"}), wanted=blob_oid,
    )
    assert reader.read(blob_oid) == ("blob", blob)


def test_remote_rejects_unrelated_blobs_bad_sizes_truncation_missing_bases_and_wrong_oid(monkeypatch):
    commit = b"wanted commit"
    root = _pack_row(1, commit)
    wanted = _oid("commit", commit)
    other = _pack_row(1, b"unrequested commit")
    blob = _pack_row(3, b"unrequested data")
    missing = _pack_row(7, _small_delta(b"a", b"b"), bytes.fromhex("a" * 40))
    invalid_delta = _pack_row(6, b"\x01\x01\x00", bytes([len(root)]))
    malformed = b"\x21" + zlib.compress(b"tree larger than declared")
    valid = _package(root)
    bad_checksum = valid[:-1] + bytes([valid[-1] ^ 1])
    reader = GitObjectReader.empty("sha1")
    for pack, error in (
        (_package(root, blob), "unrequested object type"),
        (_package(root, other), "unrequested or duplicate"),
        (_package(root, missing), "base is missing"),
        (_package(root, invalid_delta), "base length mismatch"),
        (_package(root, malformed), "declared or permitted size"),
        (_package(root[:-4]), "Truncated"),
        (bad_checksum, "checksum mismatch"),
    ):
        with pytest.raises(ValidationError, match=error):
            reader.add_pack(BytesIO(pack), allowed_types=frozenset({"commit", "tree"}), wanted=wanted)
        with pytest.raises(KeyError):
            reader.read(wanted)
    with pytest.raises(ValidationError, match="unrequested"):
        reader.add_pack(BytesIO(_package(blob)), allowed_types=frozenset({"blob"}), wanted=wanted)
    monkeypatch.setattr("mona.resolution.git_objects.MAX_OBJECT_SIZE", 4)
    with pytest.raises(ValidationError, match="object exceeds the permitted size"):
        reader.add_pack(BytesIO(valid), allowed_types=frozenset({"commit", "tree"}), wanted=wanted)
    monkeypatch.setattr("mona.resolution.git_objects.MAX_PACK_SIZE", 10)
    with pytest.raises(ValidationError, match="pack exceeds permitted bounds"):
        reader.add_pack(BytesIO(valid), allowed_types=frozenset({"commit", "tree"}), wanted=wanted)


def test_unsafe_git_path_and_symlink_components_are_rejected(tmp_path):
    repo = tmp_path / "repo"
    gitdir = repo / ".git"
    gitdir.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (gitdir / "objects").symlink_to(outside, target_is_directory=True)
    payload = b"private"
    oid = _oid("blob", payload)
    prefix = outside / oid[:2]
    prefix.mkdir()
    (prefix / oid[2:]).write_bytes(zlib.compress(b"blob 7\0" + payload))
    reader = GitObjectReader(repo)
    with pytest.raises(ValidationError, match="safely accessible"):
        reader.read(oid)
    (gitdir / "HEAD").write_text("ref: refs/heads/../../config\n")
    with pytest.raises(ValidationError, match="symbolic reference"):
        reader.resolve_ref("HEAD")

    forged = tmp_path / "forged"
    forged.mkdir()
    (forged / ".git").write_text(f"gitdir: {gitdir}\n")
    with pytest.raises(ValidationError, match="outside its common repository"):
        GitObjectReader(forged)


@pytest.mark.skipif(GIT is None, reason="Git is required only to generate fixtures")
def test_git_version_one_pack_index_and_bad_index_digest(tmp_path):
    repo = _repository(tmp_path)
    stored = b"definition in legacy pack"
    oid = _git(repo, "hash-object", "-w", "--stdin", input_data=stored).decode().strip()
    directory = repo / ".git" / "objects" / "pack"
    _git(repo, "pack-objects", "--index-version=1", str(directory / "pack"), input_data=(oid + "\n").encode())
    (repo / ".git" / "objects" / oid[:2] / oid[2:]).unlink()
    assert GitObjectReader(repo).read(oid) == ("blob", stored)
    index, = directory.glob("*.idx")
    raw = index.read_bytes()
    index.chmod(0o600)
    index.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
    with pytest.raises(ValidationError, match="index checksum mismatch"):
        GitObjectReader(repo).read(oid)
