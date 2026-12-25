import os
import shutil
import subprocess

import httpx
import pytest

from mona.contracts.common import ExecutionPolicy
from mona.contracts.diagnostics import ErrorCode, OperationError
from mona.resolution import git as git_definitions
from mona.resolution.git import read_git_definitions


def _git(repository, *args):
    return subprocess.run(["git", "-C", str(repository), *args], check=True, capture_output=True).stdout.decode().strip()


def _repository(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("Git is needed to generate a protocol fixture")
    repo = tmp_path / "repository"
    repo.mkdir()
    _git(repo, "init", "--initial-branch=main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "definition@example.org")
    _git(repo, "config", "uploadpack.allowFilter", "true")
    _git(repo, "config", "uploadpack.allowAnySHA1InWant", "true")
    (repo / "one.mona.json").write_bytes(b"old one")
    (repo / "two.mona.json").write_bytes(b"old two")
    (repo / "unrelated.bin").write_bytes(os.urandom(2**18))
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "old")
    initial = _git(repo, "rev-parse", "HEAD")
    _git(repo, "tag", "-a", "first", "-m", "first")
    _git(repo, "branch", "moving")
    (repo / "one.mona.json").write_bytes(b"new one")
    (repo / "two.mona.json").write_bytes(b"new two")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "new")
    return repo, initial, _git(repo, "rev-parse", "HEAD")


def test_local_git_reads_named_files_from_annotated_tag_and_ignores_inherited_git_configuration(tmp_path, monkeypatch):
    repo, initial, latest = _repository(tmp_path)
    hook = repo / ".git/hooks/post-checkout"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "nonexistent"))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.hooksPath")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", str(tmp_path / "unexpected-hooks"))
    monkeypatch.setenv("PATH", str(tmp_path / "no-git-executable"))
    policy = ExecutionPolicy(offline=True, allow_download=False)
    files = ("one.mona.json", "two.mona.json")
    commit, contents = read_git_definitions(str(repo), "first", files, policy=policy)
    assert commit == initial
    assert contents == dict(zip(files, (b"old one", b"old two"), strict=True))
    assert read_git_definitions(str(repo), "main", files, policy=policy) == (
        latest, dict(zip(files, (b"new one", b"new two"), strict=True)),
    )
    assert (repo / files[0]).read_bytes() == b"new one"
    with pytest.raises(OperationError) as unsafe:
        read_git_definitions(str(repo), "--help", files, policy=policy)
    assert unsafe.value.diagnostic.code is ErrorCode.INVALID_ARGUMENT


def test_git_rejects_symlink_and_ambiguous_ref(tmp_path):
    repo, _, _ = _repository(tmp_path)
    symlink = repo / "alias.mona.json"
    symlink.symlink_to("one.mona.json")
    _git(repo, "add", symlink.name)
    _git(repo, "commit", "-m", "add alias")
    with pytest.raises(OperationError) as failure:
        read_git_definitions(str(repo), "HEAD", (symlink.name,), policy=ExecutionPolicy())
    assert failure.value.diagnostic.code is ErrorCode.INVALID_SNAPSHOT
    _git(repo, "tag", "main")
    with pytest.raises(OperationError) as ambiguity:
        read_git_definitions(str(repo), "main", ("one.mona.json",), policy=ExecutionPolicy())
    assert ambiguity.value.diagnostic.code is ErrorCode.SOURCE_AMBIGUOUS


def _mock_http(monkeypatch, handler):
    original_client = httpx.Client

    def make_client(*, trust_env, follow_redirects, timeout, transport):
        assert trust_env is False and follow_redirects is False
        assert isinstance(transport, git_definitions.AnonymousHTTPTransport)
        return original_client(trust_env=trust_env, follow_redirects=follow_redirects, timeout=timeout,
                               transport=httpx.MockTransport(handler))

    monkeypatch.setattr(git_definitions.httpx, "Client", make_client)


def test_remote_git_filters_unrelated_blob_and_fixes_moving_ref_before_retrieving_files(tmp_path, monkeypatch):
    repo, initial, latest = _repository(tmp_path)
    files = ("one.mona.json", "two.mona.json")
    blob_ids = {_git(repo, "rev-parse", f"{initial}:{path}") for path in files}
    body_bytes = 0
    requested = []

    def handler(request):
        nonlocal body_bytes
        assert request.headers["Git-Protocol"] == "version=2"
        assert "Authorization" not in request.headers and "Cookie" not in request.headers
        args = ["git", "upload-pack", "--stateless-rpc"]
        suffix = "result"
        if request.method == "GET":
            args.append("--advertise-refs")
            suffix = "advertisement"
        else:
            for packet in git_definitions._packets((request.content,)):
                if isinstance(packet, bytes) and packet.startswith(b"want "):
                    requested.append(packet.decode().split()[1])
                    assert b"filter blob:none\n" in request.content
        response = subprocess.run(
            [*args, str(repo)], input=request.content, capture_output=True, check=True,
            env={**os.environ, "GIT_PROTOCOL": "version=2"},
        ).stdout
        if request.method == "POST" and b"command=ls-refs\n" in request.content:
            _git(repo, "branch", "-f", "moving", latest)
        body_bytes += len(response)
        return httpx.Response(200, stream=httpx.ByteStream(response), headers={
            "Content-Type": f"application/x-git-upload-pack-{suffix}", "Set-Cookie": "untrusted=ignored; Path=/",
        })

    _mock_http(monkeypatch, handler)
    result = read_git_definitions("https://git.example.org/repo.git", "moving", files, policy=ExecutionPolicy(allow_download=False))
    assert result == (initial, dict(zip(files, (b"old one", b"old two"), strict=True)))
    assert requested[0] == initial and set(requested[1:]) == blob_ids
    assert body_bytes < (repo / "unrelated.bin").stat().st_size
    assert _git(repo, "rev-parse", "moving") == latest


def test_nonfiltering_remote_never_receives_a_pack_request_and_offline_has_no_connection(monkeypatch):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, stream=httpx.ByteStream(
            git_definitions._packet("version 2") + git_definitions._packet("ls-refs")
            + git_definitions._packet("fetch=shallow") + b"0000"
        ), headers={"Content-Type": "application/x-git-upload-pack-advertisement"})

    _mock_http(monkeypatch, handler)
    with pytest.raises(OperationError, match="filtered definition retrieval"):
        read_git_definitions("https://git.example.org/repo.git", "main", ("one.mona.json",), policy=ExecutionPolicy())
    assert len(requests) == 1 and requests[0].method == "GET"
    with pytest.raises(OperationError) as offline:
        read_git_definitions("https://git.example.org/repo.git", "main", ("one.mona.json",), policy=ExecutionPolicy(offline=True))
    assert offline.value.diagnostic.code is ErrorCode.OFFLINE
    assert len(requests) == 1


@pytest.mark.parametrize("ignored_argument", ("filter blob:none", "deepen 1"))
def test_remote_rejects_unrequested_blob_or_second_commit_in_metadata_pack(tmp_path, monkeypatch, ignored_argument):
    repo, _, _ = _repository(tmp_path)
    fetches = []

    def handler(request):
        args = ["git", "upload-pack", "--stateless-rpc"]
        suffix = "result"
        body = request.content
        if request.method == "GET":
            args.append("--advertise-refs")
            suffix = "advertisement"
        elif b"command=fetch\n" in body:
            fetches.append(body)
            body = body.replace(git_definitions._packet(ignored_argument), b"")
        reply = subprocess.run(
            [*args, str(repo)], input=body, capture_output=True, check=True,
            env={**os.environ, "GIT_PROTOCOL": "version=2"},
        ).stdout
        return httpx.Response(200, stream=httpx.ByteStream(reply), headers={
            "Content-Type": f"application/x-git-upload-pack-{suffix}",
        })

    _mock_http(monkeypatch, handler)
    with pytest.raises(OperationError) as invalid:
        read_git_definitions("https://git.example.org/repo.git", "main", ("one.mona.json",), policy=ExecutionPolicy())
    assert invalid.value.diagnostic.code is ErrorCode.INVALID_SNAPSHOT
    assert len(fetches) == 1


def test_remote_rejects_unterminated_metadata_advertisement(monkeypatch):
    def handler(request):
        assert request.method == "GET"
        packets = b"".join(map(git_definitions._packet, ("version 2", "ls-refs", "fetch=shallow filter")))
        return httpx.Response(200, stream=httpx.ByteStream(packets), headers={
            "Content-Type": "application/x-git-upload-pack-advertisement",
        })

    _mock_http(monkeypatch, handler)
    with pytest.raises(OperationError, match="Invalid response"):
        read_git_definitions("https://git.example.org/repo.git", "main", ("one.mona.json",), policy=ExecutionPolicy())
