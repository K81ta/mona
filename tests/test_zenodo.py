import hashlib
import json
from collections import Counter
from threading import Barrier

import httpx
import pytest

from mona import cli, models

RECORDS = "https://zenodo.org/api/records"
SECRET = "test-zenodo-transfer-token"
CONTENT = f"https://downloads.example/content?signature={SECRET}"
PAYLOAD = b"test dataset"
VERSION = "124"
MEMBER = "folder/peak%20 heights.tsv"


def md5(payload):
    return hashlib.md5(payload, usedforsecurity=False).hexdigest()


def record(version):
    return {"id": int(version), "doi": f"10.5281/zenodo.{version}",
            "access": {"record": "public", "files": "public", "status": "open"}}


def file(*, member=MEMBER, payload=PAYLOAD, content=CONTENT):
    return {"key": member, "size": len(payload), "checksum": f"md5:{md5(payload).upper()}",
            "status": "completed", "links": {"content": content, "self": "https://zenodo.org/file-info"}}


@pytest.fixture
def zenodo(monkeypatch):
    requests = []
    routes = {
        f"{RECORDS}/123": (302, f"{RECORDS}/{VERSION}"),
        f"{RECORDS}/{VERSION}": (200, record(VERSION)),
        f"{RECORDS}/{VERSION}/files": (200, {"entries": [file()]}),
        CONTENT: (200, PAYLOAD),
    }

    def respond(request):
        assert request.method == "GET"
        url = str(request.url)
        requests.append(url)
        if url not in routes:
            pytest.fail(f"Unexpected Zenodo request for {request.url.host}{request.url.path}")
        status, body = routes[url]
        if callable(body):
            body = body()
        if isinstance(body, bytes):
            return httpx.Response(status, stream=httpx.ByteStream(body), headers={"Content-Length": str(len(body))})
        if isinstance(body, str):
            return httpx.Response(status, headers={"Location": body})
        return httpx.Response(status, json=body)

    init = httpx.Client.__init__

    def with_transport(self, *args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(respond)
        init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "__init__", with_transport)
    return routes, requests


def run(project, *args):
    return cli.main(["--project", str(project), *args])


def declare(project, *, version=VERSION, member=MEMBER):
    source = f'{{kind = "zenodo", record = "{version}", member = {json.dumps(member)}}}'
    (project / "mona.toml").write_text(f'version = 6\n\n[[input]]\nout = "file.tsv"\nsource = {source}\n')


@pytest.mark.parametrize("target", [
    "123", "10.5281/zenodo.123", "doi:10.5281/zenodo.123", "https://doi.org/10.5281/zenodo.123",
    "https://zenodo.org/records/123", "https://zenodo.org/record/123",
])
def test_search_resolves_targets_to_versioned_tsv(tmp_path, capsys, zenodo, target):
    _, requests = zenodo
    assert run(tmp_path, "search", "zenodo", target, "--file", "*.tsv") == 0
    result = capsys.readouterr()
    assert result.err == ""
    assert result.out == (
        "record\tdoi\tfile\tsize_bytes\tchecksum\tstatus\n"
        f"{VERSION}\t10.5281/zenodo.{VERSION}\t{MEMBER}\t{len(PAYLOAD)}\tmd5:{md5(PAYLOAD)}\tcompleted\n"
    )
    assert requests == [f"{RECORDS}/123", f"{RECORDS}/{VERSION}", f"{RECORDS}/{VERSION}/files"]


@pytest.mark.parametrize("target", [
    "0", "0123", "doi:10.5281/record.123", "https://other.example/records/123",
    f"https://user:{SECRET}@zenodo.org/records/123", f"https://zenodo.org/records/123?token={SECRET}",
])
def test_bad_targets_fail_before_metadata_request(tmp_path, capsys, zenodo, target):
    _, requests = zenodo
    assert run(tmp_path, "search", "zenodo", target) == 2
    assert requests == []
    assert SECRET not in capsys.readouterr().err


@pytest.mark.parametrize(("options", "out"), [
    ([], f"data/zenodo/{VERSION}/{MEMBER}"),
    (["--out-dir", "data"], f"data/{MEMBER}"),
    (["--out-dir", "."], MEMBER),
    (["--out", "custom.tsv"], "custom.tsv"),
])
def test_add_resolves_and_places_literal_member(tmp_path, capsys, zenodo, options, out):
    assert run(tmp_path, "add", "zenodo", "doi:10.5281/zenodo.123", "--file", "*.tsv",
               "--file", MEMBER, *options) == 0
    manifest = tmp_path / "mona.toml"
    assert models.read_manifest(manifest) == {out: {"kind": "zenodo", "record": VERSION, "member": MEMBER}}
    assert SECRET not in manifest.read_text()
    assert capsys.readouterr().out == f"out\n{out}\n"


def test_add_requires_every_glob_and_single_file_for_out(tmp_path, capsys, zenodo):
    routes, requests = zenodo
    routes[f"{RECORDS}/{VERSION}/files"][1]["entries"].append(file(member="other/second.tsv"))
    assert run(tmp_path, "add", "zenodo", "123", "--out", "file.tsv") == 2
    assert "--out requires one file" in capsys.readouterr().err
    assert run(tmp_path, "add", "zenodo", "123", "--file", "*.tsv", "--file", "*.csv") == 2
    assert "no file matches '*.csv'" in capsys.readouterr().err
    assert CONTENT not in requests
    assert not (tmp_path / "mona.toml").exists()


@pytest.mark.parametrize("target", ["doi:10.5281/zenodo.123", VERSION])
def test_parallel_fetch_uses_pinned_id_shared_catalog_and_content_links(tmp_path, capsys, zenodo, target):
    routes, requests = zenodo
    second = "another/values.csv"
    second_content = f"https://downloads.example/second?token={SECRET}"
    routes[f"{RECORDS}/{VERSION}/files"][1]["entries"].append(file(member=second, content=second_content))
    parallel = Barrier(2, timeout=5)

    def download():
        parallel.wait()
        return PAYLOAD

    routes[CONTENT] = (200, download)
    routes[second_content] = (200, download)
    assert run(tmp_path, "add", "zenodo", target, "--out-dir", ".") == 0
    manifest = (tmp_path / "mona.toml").read_text()
    assert SECRET not in manifest
    calls = Counter(requests)
    assert calls == Counter([f"{RECORDS}/{VERSION}", f"{RECORDS}/{VERSION}/files"]
                            + ([] if target == VERSION else [f"{RECORDS}/123"]))

    routes[f"{RECORDS}/123"] = (302, f"{RECORDS}/125")
    routes[f"{RECORDS}/125"] = (200, record("125"))
    routes[f"{RECORDS}/{VERSION}"][1]["links"] = {"latest": f"{RECORDS}/125"}
    requests.clear()
    assert run(tmp_path, "fetch", "--jobs", "2") == 0
    assert Counter(requests) == Counter([f"{RECORDS}/{VERSION}", f"{RECORDS}/{VERSION}/files", CONTENT, second_content])
    for member in (MEMBER, second):
        assert (tmp_path / member).read_bytes() == PAYLOAD
    result = capsys.readouterr()
    assert SECRET not in result.out + result.err
    assert not list(tmp_path.rglob(".mona-stage-*"))


@pytest.mark.parametrize("command", [("fetch",), ("lock", "--fetch"), ("restore",)])
def test_hand_edited_concept_id_fails_before_file_listing(tmp_path, capsys, zenodo, command):
    _, requests = zenodo
    declare(tmp_path, version="123")
    output = tmp_path / "file.tsv"
    output.write_bytes(PAYLOAD)
    assert run(tmp_path, "lock") == 0
    output.unlink()
    assert run(tmp_path, *command) == 1
    assert "Zenodo record 123 resolved to 124" in capsys.readouterr().err
    assert not output.exists()
    assert requests == [f"{RECORDS}/123", f"{RECORDS}/{VERSION}"]


@pytest.mark.parametrize(("section", "response", "diagnostic"), [
    ("", (200, {**record(VERSION), "metadata": {"access_right": "restricted"}}), "not publicly accessible"),
    ("", (200, {**record(VERSION), "access": {"embargo": {"active": True}}}), "not publicly accessible"),
    ("/files", (200, {"entries": []}), "no files are available"),
    ("/files", (200, {"entries": [{**file(), "status": "pending"}]}), "incomplete"),
    ("/files", (200, {"entries": [{**file(), "links": {"self": CONTENT}}]}), "no content link"),
    ("/files", (403, {}), "HTTP 403"),
    ("/files", (404, {}), "HTTP 404"),
    ("", (410, {}), "HTTP 410"),
])
def test_unavailable_records_and_files_fail_without_fallback(tmp_path, capsys, zenodo, section, response, diagnostic):
    routes, requests = zenodo
    routes[f"{RECORDS}/{VERSION}{section}"] = response
    assert run(tmp_path, "add", "zenodo", VERSION) == 2
    assert not (tmp_path / "mona.toml").exists()
    declare(tmp_path)
    assert run(tmp_path, "fetch") == 1
    assert not (tmp_path / "file.tsv").exists()
    result = capsys.readouterr()
    assert result.err.count(diagnostic) == 2
    assert SECRET not in result.out + result.err
    assert CONTENT not in requests
    expected = [f"{RECORDS}/{VERSION}"] + ([f"{RECORDS}/{VERSION}/files"] if section else [])
    assert requests == expected * 2


@pytest.mark.parametrize(("member", "diagnostic"), [("peak%20 heights.tsv", "is missing"), (MEMBER, "invalid MD5")])
def test_mismatched_key_or_malformed_metadata_prevents_transfer(tmp_path, capsys, zenodo, member, diagnostic):
    routes, requests = zenodo
    if member == MEMBER:
        routes[f"{RECORDS}/{VERSION}/files"][1]["entries"][0]["checksum"] = f"md5:{SECRET}"
        assert run(tmp_path, "add", "zenodo", VERSION) == 1
    declare(tmp_path, member=member)
    assert run(tmp_path, "fetch") == 1
    result = capsys.readouterr()
    assert diagnostic in result.err
    assert SECRET not in result.out + result.err
    assert CONTENT not in requests
    assert not (tmp_path / "file.tsv").exists()


@pytest.mark.parametrize("payload", [b"wrong length", b"too long for the published file"])
@pytest.mark.parametrize("command", [("fetch",), ("lock", "--fetch")])
def test_initial_download_verifies_zenodo_checksum_and_size(tmp_path, capsys, zenodo, payload, command):
    routes, requests = zenodo
    routes[CONTENT] = (200, payload)
    declare(tmp_path)
    assert run(tmp_path, *command) == 1
    result = capsys.readouterr()
    assert SECRET not in result.out + result.err
    assert requests.count(CONTENT) == 1
    assert not (tmp_path / "file.tsv").exists()
    assert not (tmp_path / "mona.lock").exists()
    assert not list(tmp_path.rglob(".mona-stage-*"))


def test_failed_transfer_diagnostic_hides_signed_zenodo_content_link(tmp_path, capsys, zenodo):
    routes, requests = zenodo
    routes[CONTENT] = (403, b"")
    declare(tmp_path)
    assert run(tmp_path, "fetch") == 1
    result = capsys.readouterr()
    assert requests.count(CONTENT) == 1
    assert "HTTP status 403" in result.err
    assert CONTENT not in result.err
    assert SECRET not in result.out + result.err
    assert not list(tmp_path.rglob(".mona-stage-*"))


def test_restore_uses_unchanged_local_lock_after_switching_to_zenodo(tmp_path, capsys, zenodo):
    routes, requests = zenodo
    destination = "file.tsv"
    origin = tmp_path / "local"
    origin.mkdir()
    output = origin / destination
    output.write_bytes(PAYLOAD)
    assert run(origin, "add", "local", destination) == 0
    assert run(origin, "lock") == 0
    lock = (origin / "mona.lock").read_bytes()
    assert run(origin, "add", "--replace", "zenodo", "123", "--out", destination) == 0
    assert run(origin, "status", "--check") == 0
    assert (origin / "mona.lock").read_bytes() == lock
    manifest = (origin / "mona.toml").read_bytes()
    assert SECRET.encode() not in lock + manifest
    assert CONTENT not in requests

    routes[f"{RECORDS}/{VERSION}/files"][1]["entries"][0]["checksum"] = f"md5:{md5(b'bad metadata')}"
    for label, body, code in (("matching", PAYLOAD, 0), ("differing", b"x" * len(PAYLOAD), 1)):
        clean = tmp_path / label
        clean.mkdir()
        (clean / "mona.toml").write_bytes(manifest)
        (clean / "mona.lock").write_bytes(lock)
        routes[CONTENT] = (200, body)
        assert run(clean, "restore", destination) == code
        assert (clean / "mona.lock").read_bytes() == lock
        if code == 0:
            assert (clean / destination).read_bytes() == PAYLOAD
        else:
            assert not (clean / destination).exists()
        assert not list(clean.rglob(".mona-stage-*"))
    result = capsys.readouterr()
    assert SECRET not in result.out + result.err
