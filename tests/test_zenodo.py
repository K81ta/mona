import hashlib
import json
from collections import Counter
from csv import DictReader
from threading import Barrier
from unittest.mock import Mock

import httpx
import pytest

from mona import cli, models
from mona.http import MetadataClient
from mona.providers import LocatedSource, ProviderClient
from mona.providers import zenodo as provider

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


@pytest.mark.parametrize("target", ["123", "10.5281/zenodo.123"])
@pytest.mark.parametrize("member", [MEMBER, "--draft.tsv"])
def test_search_resolves_targets_to_versioned_tsv(tmp_path, capsys, zenodo, target, member):
    routes, requests = zenodo
    routes[f"{RECORDS}/{VERSION}/files"] = (200, {"entries": [file(member=member)]})
    assert run(tmp_path, "search", f"zenodo:{target}", "--glob", "*.tsv") == 0
    result = capsys.readouterr()
    assert result.err == ""
    item, = DictReader(result.out.splitlines(), delimiter="\t")
    assert item == {"record": VERSION, "doi": f"10.5281/zenodo.{VERSION}", "file": member,
                    "size_bytes": str(len(PAYLOAD)), "checksum": f"md5:{md5(PAYLOAD)}",
                    "status": "completed", "source": f"zenodo:{VERSION}"}
    assert requests == [f"{RECORDS}/123", f"{RECORDS}/{VERSION}", f"{RECORDS}/{VERSION}/files"]
    selection = [item["source"], "--file", item["file"]]
    expected = {"kind": "zenodo", "record": VERSION, "member": member}
    assert run(tmp_path, "add", *selection, "--out", "added.tsv") == 0
    assert run(tmp_path, "add", "replaced.tsv") == 0
    assert run(tmp_path, "replace", "replaced.tsv", *selection) == 0
    assert models.read_manifest(tmp_path / "mona.toml") == {"added.tsv": expected, "replaced.tsv": expected}
    assert requests.count(f"{RECORDS}/123") == 1


@pytest.mark.parametrize("target", [
    "doi:10.5281/zenodo.123", "https://doi.org/10.5281/zenodo.123",
    "https://zenodo.org/records/123", "https://zenodo.org/record/123",
])
def test_provider_resolves_record_aliases(zenodo, target):
    with MetadataClient() as client:
        row, = provider.search(client, {"target": target})
    assert (row["record"], row["file"]) == (VERSION, MEMBER)


@pytest.mark.parametrize("target", [
    "0", "0123", "doi:10.5281/record.123", "https://other.example/records/123",
    f"https://user:{SECRET}@zenodo.org/records/123", f"https://zenodo.org/records/123?token={SECRET}",
])
def test_bad_targets_fail_before_metadata_request(tmp_path, capsys, zenodo, target):
    _, requests = zenodo
    assert run(tmp_path, "search", f"zenodo:{target}") == 2
    assert requests == []
    assert SECRET not in capsys.readouterr().err


@pytest.mark.parametrize(("options", "out"), [
    ([], f"data/zenodo/{VERSION}/{MEMBER}"),
    (["--out-dir", "data"], f"data/{MEMBER}"),
    (["--out-dir", "."], MEMBER),
    (["--out", "custom.tsv"], "custom.tsv"),
])
def test_add_resolves_and_places_literal_member(tmp_path, capsys, zenodo, options, out):
    assert run(tmp_path, "add", "zenodo:10.5281/zenodo.123", "--glob", "*.tsv",
               "--file", MEMBER, *options) == 0
    manifest = tmp_path / "mona.toml"
    assert models.read_manifest(manifest) == {out: {"kind": "zenodo", "record": VERSION, "member": MEMBER}}
    assert SECRET not in manifest.read_text()
    assert capsys.readouterr().out == f"out\n{out}\n"


def test_add_requires_every_glob_and_single_file_for_out(tmp_path, capsys, zenodo):
    routes, requests = zenodo
    routes[f"{RECORDS}/{VERSION}/files"][1]["entries"].append(file(member="other/second.tsv"))
    assert run(tmp_path, "add", "zenodo:123", "--out", "file.tsv") == 2
    assert "--out" in capsys.readouterr().err
    assert run(tmp_path, "add", "zenodo:123", "--glob", "*.tsv", "--glob", "*.csv") == 2
    assert "*.csv" in capsys.readouterr().err
    assert CONTENT not in requests
    assert not (tmp_path / "mona.toml").exists()


@pytest.mark.parametrize(("selectors", "members"), [
    (["--file", "sample[1].tsv"], ["sample[1].tsv"]),
    (["--glob", "sample[1].tsv"], ["sample1.tsv"]),
    (["--file", "right/shared.tsv"], ["right/shared.tsv"]),
    (["--glob", "shared.tsv"], ["left/shared.tsv", "right/shared.tsv"]),
    (["--glob", "left/*.tsv"], ["left/shared.tsv"]),
    (["--file", "sample[1].tsv", "--file", "right/shared.tsv", "--glob", "*.tsv", "--glob", "shared.tsv"],
     ["left/shared.tsv", "right/shared.tsv", "sample1.tsv", "sample[1].tsv"]),
])
def test_search_and_add_apply_literal_and_glob_selectors(tmp_path, capsys, zenodo, selectors, members):
    routes, _ = zenodo
    routes[f"{RECORDS}/{VERSION}/files"] = (200, {"entries": [
        file(member=member) for member in (
            "sample[1].tsv", "sample1.tsv", "left/shared.tsv", "right/shared.tsv", "sample2.TSV",
        )
    ]})
    target = f"zenodo:{VERSION}"
    assert run(tmp_path, "search", target, *selectors) == 0
    rows = list(DictReader(capsys.readouterr().out.splitlines(), delimiter="\t"))
    assert sorted(row["file"] for row in rows) == sorted(members)
    assert {row["source"] for row in rows} == {target}
    assert run(tmp_path, "add", target, "--out-dir", ".", *selectors) == 0
    assert models.read_manifest(tmp_path / "mona.toml") == {
        member: {"kind": "zenodo", "record": VERSION, "member": member} for member in members
    }


def test_search_omits_unregistrable_zenodo_keys_without_hiding_valid_files(tmp_path, capsys, zenodo):
    routes, _ = zenodo
    routes[f"{RECORDS}/{VERSION}/files"][1]["entries"].append(file(member="part:name.tsv"))
    target = f"zenodo:{VERSION}"
    assert run(tmp_path, "search", target) == 0
    output = capsys.readouterr()
    row, = DictReader(output.out.splitlines(), delimiter="\t")
    assert (row["source"], row["file"]) == (target, MEMBER)
    assert "part:name.tsv" in output.err
    assert run(tmp_path, "add", target, "--file", "part:name.tsv", "--out", "file.tsv") == 2
    assert not (tmp_path / "mona.toml").exists()
    assert run(tmp_path, "add", row["source"], "--file", row["file"], "--out", "file.tsv") == 0
    assert run(tmp_path, "sync") == 0
    assert (tmp_path / "file.tsv").read_bytes() == PAYLOAD


def test_search_and_pinned_lookup_keep_separate_inventories(zenodo):
    routes, _ = zenodo
    routes[f"{RECORDS}/{VERSION}/files"][1]["entries"].append(file(member="part:name.tsv"))
    source = {"kind": "zenodo", "record": VERSION, "member": MEMBER}
    diagnostics = []
    with MetadataClient() as metadata:
        client = ProviderClient(metadata)
        assert client.locate_source(source) == LocatedSource(CONTENT, len(PAYLOAD), f"md5:{md5(PAYLOAD)}")
        row, = client.search_zenodo({"target": "123"}, diagnostic=diagnostics.append)
        assert (row["record"], row["file"]) == (VERSION, MEMBER)
        assert diagnostics == [f"Zenodo record {VERSION}: ignoring unregistrable file key 'part:name.tsv'"]
        with pytest.raises(provider.ZenodoError, match=f"record 123 resolved to {VERSION}"):
            client.locate_source(source | {"record": "123"})


@pytest.mark.parametrize("target", ["10.5281/zenodo.123", VERSION])
def test_parallel_sync_uses_pinned_id_shared_catalog_and_content_links(tmp_path, capsys, zenodo, target, monkeypatch):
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
    assert run(tmp_path, "add", f"zenodo:{target}", "--out-dir", ".") == 0
    manifest = (tmp_path / "mona.toml").read_text()
    assert SECRET not in manifest
    calls = Counter(requests)
    assert calls == Counter([f"{RECORDS}/{VERSION}", f"{RECORDS}/{VERSION}/files"]
                            + ([] if target == VERSION else [f"{RECORDS}/123"]))

    routes[f"{RECORDS}/123"] = (302, f"{RECORDS}/125")
    routes[f"{RECORDS}/125"] = (200, record("125"))
    routes[f"{RECORDS}/{VERSION}"][1]["links"] = {"latest": f"{RECORDS}/125"}
    requests.clear()
    new_future = Mock(wraps=provider.Future)
    load_record = Mock(wraps=provider._record)
    load_files = Mock(wraps=provider._files)
    monkeypatch.setattr(provider, "Future", new_future)
    monkeypatch.setattr(provider, "_record", load_record)
    monkeypatch.setattr(provider, "_files", load_files)
    assert run(tmp_path, "sync", "--jobs", "2") == 0
    assert Counter(requests) == Counter([f"{RECORDS}/{VERSION}", f"{RECORDS}/{VERSION}/files", CONTENT, second_content])
    load_record.assert_called_once()
    metadata = load_record.call_args.args[0]
    load_record.assert_called_with(metadata, VERSION, pinned=True)
    load_files.assert_called_once_with(metadata, VERSION, skip_invalid_keys=True)
    new_future.assert_called_once_with()
    for member in (MEMBER, second):
        assert (tmp_path / member).read_bytes() == PAYLOAD
    result = capsys.readouterr()
    assert SECRET not in result.out + result.err
    assert not list(tmp_path.rglob(".mona-stage-*"))


@pytest.mark.parametrize("command", [("sync",), ("sync", "--update"), ("sync", "--locked")])
def test_hand_edited_concept_id_fails_before_file_listing(tmp_path, capsys, zenodo, command):
    _, requests = zenodo
    declare(tmp_path, version="123")
    output = tmp_path / "file.tsv"
    output.write_bytes(PAYLOAD)
    assert run(tmp_path, "sync") == 0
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
    assert run(tmp_path, "add", f"zenodo:{VERSION}") == 2
    assert not (tmp_path / "mona.toml").exists()
    declare(tmp_path)
    assert run(tmp_path, "sync") == 1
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
        assert run(tmp_path, "add", f"zenodo:{VERSION}") == 1
    declare(tmp_path, member=member)
    assert run(tmp_path, "sync") == 1
    result = capsys.readouterr()
    assert diagnostic in result.err
    assert SECRET not in result.out + result.err
    assert CONTENT not in requests
    assert not (tmp_path / "file.tsv").exists()


@pytest.mark.parametrize("payload", [b"wrong length", b"too long for the published file"])
@pytest.mark.parametrize("command", [("sync",), ("sync", "--update")])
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
    assert run(tmp_path, "sync") == 1
    result = capsys.readouterr()
    assert requests.count(CONTENT) == 1
    assert "HTTP status 403" in result.err
    assert CONTENT not in result.err
    assert SECRET not in result.out + result.err
    assert not list(tmp_path.rglob(".mona-stage-*"))


def test_locked_sync_uses_unchanged_local_lock_after_switching_to_zenodo(tmp_path, capsys, zenodo):
    routes, requests = zenodo
    destination = "file.tsv"
    origin = tmp_path / "local"
    origin.mkdir()
    output = origin / destination
    output.write_bytes(PAYLOAD)
    assert run(origin, "add", destination) == 0
    assert run(origin, "sync") == 0
    lock = (origin / "mona.lock").read_bytes()
    assert run(origin, "replace", destination, "zenodo:123") == 0
    assert run(origin, "check", "--manifest") == 0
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
        assert run(clean, "sync", "--locked", destination) == code
        assert (clean / "mona.lock").read_bytes() == lock
        if code == 0:
            assert (clean / destination).read_bytes() == PAYLOAD
        else:
            assert not (clean / destination).exists()
        assert not list(clean.rglob(".mona-stage-*"))
    result = capsys.readouterr()
    assert SECRET not in result.out + result.err
