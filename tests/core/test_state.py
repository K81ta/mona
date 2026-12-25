"""Machine state is separate from pinned data and can be rebuilt safely."""

from pathlib import Path

import pytest

from mona.core import state as workspace_state
from mona.core.canonical import ValidationError, digest
from mona.core.models import Content, LogicalInput, Source
from mona.core.snapshot import (
    INTENT_DOMAIN,
    REQUEST_DOMAIN,
    RequestResolution,
    Snapshot,
)
from mona.core.state import (
    Availability,
    FileIdentity,
    Ownership,
    PlacementMethod,
    Verification,
    WorkspaceEntry,
    WorkspaceState,
    read_state,
    rebuild_state,
    write_state,
)

_SNAPSHOT_ID = "snapshot:sha256:" + "a" * 64
_EXPECTED_BYTES = b"abc"
_CONTENT = Content.from_bytes(_EXPECTED_BYTES)


def _snapshot(*paths: str) -> Snapshot:
    inputs = tuple(
        LogicalInput(f"test-{index}", path, (Source("local"),), _CONTENT)
        for index, path in enumerate(paths)
    )
    request = RequestResolution("local-data", digest(REQUEST_DOMAIN, list(paths)), tuple(item.id for item in inputs))
    return Snapshot(inputs, (request,), digest(INTENT_DOMAIN, list(paths)))


def test_workspace_state_round_trips_without_precision_loss(tmp_path):
    data = tmp_path / "data"
    data.write_bytes(_EXPECTED_BYTES)
    fingerprint = FileIdentity.from_stat(data.stat())
    assert int(fingerprint.mtime_ns) == data.stat().st_mtime_ns
    entry = WorkspaceEntry("a", "data", Availability.AVAILABLE, Verification.VERIFIED, Ownership.MONA,
                           PlacementMethod.COPY, file_identity=fingerprint)
    state = WorkspaceState(_SNAPSHOT_ID, (entry,))
    assert read_state(tmp_path) is None
    write_state(tmp_path, state)
    assert read_state(tmp_path) == state
    with pytest.raises(FileExistsError):
        write_state(tmp_path, WorkspaceState())
    assert read_state(tmp_path) == state
    write_state(tmp_path, WorkspaceState(), overwrite=True)
    assert read_state(tmp_path) == WorkspaceState()
    assert data.read_bytes() == _EXPECTED_BYTES


def test_released_entry_can_report_available_user_file_without_active_placement():
    valid = WorkspaceEntry("a", "data", Availability.AVAILABLE, Verification.NOT_CHECKED,
                           ownership=Ownership.USER, released=True)
    assert WorkspaceState.from_json(WorkspaceState(_SNAPSHOT_ID, (valid,)).to_json()).entries == (valid,)
    with pytest.raises(ValidationError, match="released"):
        WorkspaceEntry("a", "data", Availability.AVAILABLE, Verification.VERIFIED,
                       placement=PlacementMethod.EXISTING, released=True)
    with pytest.raises(ValidationError, match="available"):
        WorkspaceEntry("a", "data", Availability.MISSING, Verification.VERIFIED)


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b'{"schema":1}',
        b'{"schema":"mona.state/1","entries":[],"snapshot_id":null,"snapshot_id":null}',
        b'{"schema":"mona.state/1","entries":{},"snapshot_id":null}',
        b'{"schema":"mona.state/1","entries":[],"snapshot_id":"bad"}',
    ],
)
def test_corrupt_state_is_rejected_and_not_rewritten(tmp_path, payload):
    location = tmp_path / ".mona" / "workspace.json"
    location.parent.mkdir()
    location.write_bytes(payload)
    with pytest.raises(ValidationError):
        read_state(tmp_path)
    assert location.read_bytes() == payload


def test_rebuild_separates_availability_verification_and_ownership(tmp_path):
    run = ("ok", "modified", "missing", "conflict", "wrong-size")
    for path, data in {"ok": _EXPECTED_BYTES, "modified": b"xyz", "wrong-size": b"x"}.items():
        (tmp_path / path).write_bytes(data)
    (tmp_path / "conflict").mkdir()
    snapshot = _snapshot(*run)

    fast = rebuild_state(tmp_path, snapshot)
    by_path = {entry.path: entry for entry in fast.entries}
    assert fast.snapshot_id == snapshot.snapshot_id
    assert by_path["ok"].verification is Verification.NOT_CHECKED
    assert by_path["modified"].verification is Verification.NOT_CHECKED
    assert by_path["wrong-size"].verification is Verification.MISMATCH

    strict = rebuild_state(tmp_path, snapshot, verify=True)
    by_path = {entry.path: entry for entry in strict.entries}
    assert by_path["ok"].verification is Verification.VERIFIED
    assert by_path["modified"].verification is Verification.MISMATCH
    assert by_path["missing"].availability is Availability.MISSING
    assert by_path["conflict"].availability is Availability.CONFLICT
    assert all(entry.ownership is Ownership.UNKNOWN for entry in strict.entries)
    assert all(entry.file_identity is None and not entry.released for entry in strict.entries)
    assert (tmp_path / "modified").read_bytes() == b"xyz"
    assert not (tmp_path / ".mona").exists()


def test_rebuild_does_not_traverse_data_symlinks(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    data = outside / "data"
    data.write_bytes(_EXPECTED_BYTES)
    (root / "linked-file").symlink_to(data)
    (root / "linked-directory").symlink_to(outside, target_is_directory=True)
    entries = rebuild_state(root, _snapshot("linked-file", "linked-directory/data"), verify=True).entries
    assert all(entry.availability is Availability.CONFLICT for entry in entries)
    assert all(entry.verification is Verification.UNKNOWN for entry in entries)
    assert data.read_bytes() == _EXPECTED_BYTES


@pytest.mark.parametrize("links_directory", [False, True])
def test_state_access_refuses_symlink_targets(tmp_path: Path, links_directory):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    original = outside / "workspace.json"
    original.write_bytes(b"original")
    if links_directory:
        link = root / ".mona"
        link.symlink_to(outside, target_is_directory=True)
    else:
        (root / ".mona").mkdir()
        link = root / ".mona" / "workspace.json"
        link.symlink_to(original)

    with pytest.raises(OSError):
        read_state(root)
    with pytest.raises(OSError):
        write_state(root, WorkspaceState(), overwrite=True)
    assert link.is_symlink()
    assert original.read_bytes() == b"original"


def test_rebuild_rechecks_original_path_after_reading(tmp_path, monkeypatch):
    subdir = tmp_path / "inputs"
    subdir.mkdir()
    (subdir / "file").write_bytes(_EXPECTED_BYTES)
    check_inode = workspace_state._unchanged

    def move_after_read(parent, name, fd, expected):
        result = check_inode(parent, name, fd, expected)
        subdir.rename(tmp_path / "moved")
        return result

    monkeypatch.setattr(workspace_state, "_unchanged", move_after_read)
    entry, = rebuild_state(tmp_path, _snapshot("inputs/file"), verify=True).entries
    assert entry.availability is Availability.UNKNOWN
    assert entry.verification is Verification.UNKNOWN
    assert (tmp_path / "moved" / "file").read_bytes() == _EXPECTED_BYTES
