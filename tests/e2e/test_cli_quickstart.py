"""AT-52 exercises basic public acquisition and standalone restoration."""

from mona.core.snapshot import read_snapshot


def test_at52_public_acquisition_and_standalone_restore_use_normal_commands(
    mona_cli,
    mona_origin,
    tmp_path,
    monkeypatch,
):
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    origin_path = "/research-input.bin"
    payload = b"fixed public archive fixture\n"
    mona_origin.payloads[origin_path] = payload
    assert not mona_cli.cache.root.exists()
    commands = [
        ("init",),
        ("add", mona_origin.url + origin_path),
        ("sync",),
    ]
    for command in commands:
        status, result = mona_cli(*command)
        assert (status, result["status"]) == (0, "success"), result
    assert (project / "research-input.bin").read_bytes() == payload
    snapshot_path = project / "inputs.mona.json"
    definition = read_snapshot(snapshot_path)
    assert definition.inputs[0].content.size == len(payload)
    assert mona_origin.body_calls[origin_path] == 1

    # Exercise the standalone entry point with different cache and project state.
    target = tmp_path / "restore"
    target.mkdir()
    share = tmp_path / "share.mona.json"
    share.write_bytes(snapshot_path.read_bytes())
    monkeypatch.chdir(target)
    from mona.storage.cache import PrivateCache
    from mona.storage.service import StorageService
    from mona.storage.transfer import TransferEngine

    clean_storage = StorageService(
        cache=PrivateCache(tmp_path / "clean-cache"),
        transfer=TransferEngine(retries=0, body_opener=mona_origin.open_body),
    )
    status, result = mona_cli("restore", share, storage=clean_storage)
    assert (status, result["status"]) == (0, "success"), result
    assert result["summary"]["snapshot_id"] == definition.snapshot_id
    assert (target / "research-input.bin").read_bytes() == payload
    assert mona_origin.body_calls[origin_path] == 2
    assert not (target / "mona.toml").exists()
