"""Workspace ownership regressions exercised while an archive body is in flight."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from lifecycle_fixtures import invoke, project_cli

from mona.core.models import Content


@pytest.mark.parametrize("match", [True, False])
def test_concurrent_workspace_publication_preserves_external_winner(
    tmp_path,
    mona_cli,
    mona_origin,
    match,
):
    root = tmp_path / "project"
    invoke(mona_cli, "init", root)
    cli = project_cli(mona_cli, root)
    payload = b"archive data"
    outside_bytes = payload if match else b"outside data"
    mona_origin.payloads["/source"] = payload
    cli("add", mona_origin.url + "/source", "--output", "nested/output")
    started, resume = Event(), Event()
    mona_origin.body_barriers["/source"] = (started, resume)

    destination = root / "nested/output"
    with ThreadPoolExecutor(1) as worker:
        operation = worker.submit(mona_cli, "sync", "--project", root)
        try:
            assert started.wait(5)
            destination.parent.mkdir(exist_ok=True)
            destination.write_bytes(outside_bytes)
            before = destination.stat()
        finally:
            resume.set()
        status, result = operation.result(timeout=5)

    assert destination.read_bytes() == outside_bytes
    assert destination.stat().st_ino == before.st_ino
    assert mona_origin.body_calls == {"/source": 1}
    if match:
        assert status == 0, result
        cli("verify", "--offline")
        status, denied = mona_cli("release", "nested/output", "--project", root)
        assert status != 0
        assert "ownership_unknown" in {item["code"] for item in denied["diagnostics"]}
        assert destination.read_bytes() == payload
    else:
        assert status != 0, result
        assert {item["code"] for item in result["diagnostics"]} & {
            "content_mismatch",
            "path_conflict",
        }


def test_workspace_parent_changed_during_transfer_cannot_redirect_placement(
    tmp_path,
    mona_cli,
    mona_origin,
):
    root = tmp_path / "project"
    outside = tmp_path / "other-analysis"
    outside.mkdir()
    invoke(mona_cli, "init", root)
    cli = project_cli(mona_cli, root)
    payload = b"archive data"
    mona_origin.payloads["/source"] = payload
    origin_digest = Content.from_bytes(payload)
    cli(
        "add",
        mona_origin.url + "/source",
        "--output",
        "nested/output",
        "--sha256",
        origin_digest.sha256,
    )
    started, resume = Event(), Event()
    mona_origin.body_barriers["/source"] = (started, resume)

    parent = root / "nested"
    with ThreadPoolExecutor(1) as worker:
        operation = worker.submit(mona_cli, "sync", "--project", root)
        try:
            assert started.wait(5)
            if parent.is_dir():
                parent.rmdir()
            parent.symlink_to(outside, target_is_directory=True)
        finally:
            resume.set()
        status, result = operation.result(timeout=5)

    assert status != 0, result
    assert {item["code"] for item in result["diagnostics"]} & {
        "invalid_path",
        "path_conflict",
    }
    assert parent.is_symlink()
    assert not tuple(outside.iterdir())
    assert mona_origin.body_calls == {"/source": 1}
