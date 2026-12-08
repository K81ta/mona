import gzip
import hashlib
import json
from contextlib import contextmanager
from types import SimpleNamespace

import httpx
import pytest

from mona import cli, fetcher, http, models

OUT = "data/file.gz"
URL = "https://example.org/archive"
ETAG = '"original"'


class BrokenStream(httpx.SyncByteStream):
    def __init__(self, prefix, message, *, error=httpx.ReadError):
        self.prefix = prefix
        self.message = message
        self.error = error

    def __iter__(self):
        yield self.prefix
        raise self.error(self.message)


@pytest.fixture
def clock(monkeypatch):
    state = SimpleNamespace(now=0.0, delays=[])

    def pause(_, delay):
        state.delays.append(delay)
        state.now += delay

    monkeypatch.setattr(http.RetryPolicy, "pause", pause)
    monkeypatch.setattr(http, "time", SimpleNamespace(monotonic=lambda: state.now, time=lambda: 0.0))
    return state


def client_for(monkeypatch, handler):
    client = httpx.Client
    transport = httpx.MockTransport(handler)

    def make_client(**kwargs):
        return client(**(kwargs | {"transport": transport}))

    monkeypatch.setattr(httpx, "Client", make_client)


def sync_command(project, wire, *, checksum=True):
    content = f'version = 6\n\n[[input]]\nout = "{OUT}"\n[input.source]\nkind = "url"\nurl = "{URL}"\n'
    if checksum:
        md5 = hashlib.md5(wire, usedforsecurity=False).hexdigest()
        content += f'checksum = "md5:{md5}"\n'
    (project / "mona.toml").write_text(content, encoding="utf-8")
    return ["--project", str(project), "sync"]


def replace_command(project, wire, *, same_source=False):
    kind = "url" if same_source else "local"
    content = f'version = 6\n\n[[input]]\nout = "{OUT}"\n[input.source]\nkind = "{kind}"\n'
    if same_source:
        content += f'url = "{URL}"\n'
    (project / "mona.toml").write_text(content, encoding="utf-8")
    records = {OUT: {"size_bytes": len(wire), "sha256": hashlib.sha256(wire).hexdigest()}}
    (project / "mona.lock").write_text(models.serialize_lock(records), encoding="utf-8")
    return ["--project", str(project), "replace", "--verify"]


def assert_locked(project, wire, capsys):
    digest = hashlib.sha256(wire).hexdigest()
    assert (project / OUT).read_bytes() == wire
    assert json.loads((project / "mona.lock").read_bytes()) == {
        "lock_version": 6, "files": {OUT: {"size_bytes": len(wire), "sha256": digest}},
    }
    assert not list(project.rglob(".mona-stage-*"))
    stdout, stderr = capsys.readouterr()
    assert not stderr
    assert stdout == f"out\tsize_bytes\tsha256\n{OUT}\t{len(wire)}\t{digest}\n"


def reply(body, *, status=200, headers=None):
    return httpx.Response(status, stream=httpx.ByteStream(body), headers=headers)


@pytest.mark.parametrize("case", [
    "valid", "multiple-slices", "ignored", "wrong-start", "wrong-total", "truncated", "disconnect-on-206",
    "oversized", "changed-etag", "missing-etag-on-206", "changed-encoding", "unsatisfiable", "unsatisfiable-at-size",
    "weak", "no-etag",
])
def test_sync_range_resume(tmp_path, monkeypatch, capsys, clock, case):
    wire = gzip.compress(b"first", mtime=0) + gzip.compress(b"second", mtime=0)
    offset = len(wire) if case == "unsatisfiable-at-size" else 6
    start, end, total = offset, len(wire) - 1, len(wire)
    ranged = (f"bytes={offset}-", ETAG)
    full = (None, None)
    requests = []
    representation = {"ETag": ETAG, "Content-Encoding": "gzip", "Content-Length": str(len(wire))}
    keep_first = case in {"valid", "multiple-slices", "disconnect-on-206"}
    initial_prefix = wire[:offset] if keep_first else b"\0" * offset
    headers = representation.copy()
    if case == "weak":
        headers["ETag"] = f"W/{ETAG}"
    elif case == "no-etag":
        del headers["ETag"]
    first = httpx.Response(200, stream=BrokenStream(initial_prefix, "disconnect"), headers=headers)
    after_restart = reply(wire, headers=representation)

    if case in {"weak", "no-etag"}:
        responses, expected = [first, after_restart], [full, full]
    elif case == "ignored":
        responses, expected = [first, after_restart], [full, ranged]
    elif case in {"unsatisfiable", "unsatisfiable-at-size"}:
        error = reply(b"", status=416, headers={"Content-Range": f"bytes */{total}"})
        responses, expected = [first, error, after_restart], [full, ranged, full]
    else:
        body = wire[offset:]
        part_headers = representation.copy()
        if case == "wrong-start":
            start -= 1
        elif case == "wrong-total":
            total += 1
        elif case == "truncated":
            body = body[:-1]
        elif case == "oversized":
            body += b"\0"
        elif case == "changed-etag":
            part_headers["ETag"] = '"changed"'
        elif case == "missing-etag-on-206":
            del part_headers["ETag"]
        elif case == "changed-encoding":
            del part_headers["Content-Encoding"]
        elif case == "multiple-slices":
            end = start + 2
            body = wire[start:end + 1]
        part_headers["Content-Range"] = f"bytes {start}-{end}/{total}"
        part_headers["Content-Length"] = str(end - start + 1)
        if case == "disconnect-on-206":
            part = httpx.Response(206, stream=BrokenStream(body[:3], "disconnect"), headers=part_headers)
        else:
            part = reply(body, status=206, headers=part_headers)
        responses, expected = [first, part], [full, ranged]
        if case == "multiple-slices":
            for start in range(end + 1, total, 3):
                stop = min(start + 3, total)
                responses.append(reply(wire[start:stop], status=206, headers={
                    **representation,
                    "Content-Range": f"bytes {start}-{stop - 1}/{total}",
                    "Content-Length": str(stop - start),
                }))
                expected.append((f"bytes={start}-", ETAG))
        elif case == "disconnect-on-206":
            start += 3
            responses.append(reply(wire[start:], status=206, headers={
                **representation,
                "Content-Range": f"bytes {start}-{end}/{total}",
                "Content-Length": str(end - start + 1),
            }))
            expected.append((f"bytes={start}-", ETAG))
        elif case != "valid":
            responses.append(after_restart)
            expected.append(full)

    def respond(request):
        assert request.headers["Accept-Encoding"] == "identity"
        requests.append((request.headers.get("Range"), request.headers.get("If-Range")))
        return responses.pop(0)

    client_for(monkeypatch, respond)
    assert cli.main(sync_command(tmp_path, wire)) == 0
    assert requests == expected and not responses
    if case == "multiple-slices":
        assert len(requests) > http.RETRIES + 1
        assert clock.delays == [0.25]
    elif case == "disconnect-on-206":
        assert clock.delays == [0.25, 0.5]
    assert_locked(tmp_path, wire, capsys)


@pytest.mark.parametrize(("out", "source", "lock", "code", "message"), [
    ("unknown", "zenodo:1256592", "present", 2, "unknown output path"),
    (OUT, "local", "present", 2, "requires a remote source"),
    (OUT, OUT, "present", 2, "requires a remote source"),
    (OUT, "zenodo:1256592", "missing", 2, "missing mona.lock"),
    (OUT, "zenodo:1256592", "invalid", 2, "invalid mona.lock JSON"),
    (OUT, "zenodo:1256592", "empty", 1, "no locked digest"),
])
def test_replace_verify_preflights_before_archive_request(tmp_path, monkeypatch, capsys, out, source, lock, code, message):
    command = replace_command(tmp_path, b"data")
    manifest_path = tmp_path / "mona.toml"
    lock_path = tmp_path / "mona.lock"
    before = manifest_path.read_bytes()
    if lock == "missing":
        lock_path.unlink()
    elif lock == "invalid":
        lock_path.write_bytes(b"invalid lock")
    elif lock == "empty":
        lock_path.write_text(models.serialize_lock({}), encoding="utf-8")

    def forbidden(*args, **kwargs):
        pytest.fail("invalid replacement reached the network")

    monkeypatch.setattr(httpx, "Client", forbidden)
    assert cli.main([*command, out, source]) == code
    assert message in capsys.readouterr().err
    assert manifest_path.read_bytes() == before


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(("checksum", "lock_change", "message"), [
    ("md5", None, None),
    ("sha256", None, None),
    ("wrong-md5", None, "Transfer checksum mismatch"),
    ("wrong-sha256", None, "Transfer checksum mismatch"),
    ("md5", "sha256", "Source mismatch"),
    ("md5", "size_bytes", "Source mismatch"),
])
def test_replace_verify_checks_lock_and_url_checksum(
    tmp_path, monkeypatch, capsys, dry_run, checksum, lock_change, message,
):
    wire = b"data"
    command = replace_command(tmp_path, wire)
    manifest_path, lock_path = tmp_path / "mona.toml", tmp_path / "mona.lock"
    if lock_change is not None:
        records = models.loads_lock(lock_path.read_bytes())
        records[OUT][lock_change] = 0 if lock_change == "size_bytes" else "0" * 64
        lock_path.write_text(models.serialize_lock(records), encoding="utf-8")
    manifest_before, lock_before = manifest_path.read_bytes(), lock_path.read_bytes()
    destination = tmp_path / OUT
    destination.parent.mkdir()
    destination.write_bytes(b"pre-existing local data")
    algorithm = checksum.removeprefix("wrong-")
    digest_input = b"wrong" if checksum.startswith("wrong-") else wire
    digest = hashlib.new(algorithm, digest_input, usedforsecurity=False).hexdigest()
    argument = f"{algorithm}:{digest}"
    requests = []

    def respond(request):
        requests.append(str(request.url))
        return reply(wire)

    client_for(monkeypatch, respond)
    args = [*command, OUT, URL, "--checksum", argument]
    if dry_run:
        args.append("--dry-run")
    assert cli.main(args) == int(message is not None)
    assert requests == [URL]
    stdout, stderr = capsys.readouterr()
    if message is not None:
        assert message in stderr
        assert stdout == ""
    elif dry_run:
        assert not stderr
        header, row = stdout.splitlines()
        assert header == "out\taction\tsource\tchanges"
        out, action, source, changes = row.split("\t")
        assert (out, action, json.loads(source)) == (OUT, "replace", {"kind": "url", "url": URL, "checksum": argument})
        assert changes
    else:
        assert not stderr
        assert stdout == f"out\n{OUT}\n"
        assert models.loads_manifest(manifest_path.read_bytes()) == {
            OUT: {"kind": "url", "url": URL, "checksum": argument},
        }
    if dry_run or message is not None:
        assert manifest_path.read_bytes() == manifest_before
    assert lock_path.read_bytes() == lock_before
    assert destination.read_bytes() == b"pre-existing local data"
    assert list(destination.parent.iterdir()) == [destination]


def test_replace_verify_checks_unchanged_declaration_and_resets_digest(tmp_path, monkeypatch, capsys, clock):
    wire = b"data"
    command = replace_command(tmp_path, wire, same_source=True)
    before = (tmp_path / "mona.toml").stat()
    requests = []
    headers = {"ETag": ETAG, "Content-Length": str(len(wire))}
    responses = [
        reply(b"bad!"),
        httpx.Response(200, stream=BrokenStream(b"bad", "disconnect"), headers=headers),
        reply(wire, headers=headers),
    ]

    def respond(request):
        requests.append((request.headers.get("Range"), request.headers.get("If-Range")))
        return responses.pop(0)

    client_for(monkeypatch, respond)
    assert cli.main([*command, OUT, URL]) == 1
    assert "Source mismatch" in capsys.readouterr().err
    assert cli.main([*command, OUT, URL]) == 0
    assert capsys.readouterr().out == f"out\n{OUT}\n"
    assert requests == [(None, None), (None, None), ("bytes=3-", ETAG)]
    assert not responses
    after = (tmp_path / "mona.toml").stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    assert {path.name for path in tmp_path.iterdir()} == {"mona.toml", "mona.lock"}


@pytest.mark.parametrize(("failure", "code"), [("unavailable", 1), ("interrupt", 130)])
@pytest.mark.parametrize("dry_run", [False, True])
def test_replace_verify_preserves_project_on_failed_transfer(tmp_path, monkeypatch, capsys, failure, code, dry_run):
    command = replace_command(tmp_path, b"data")
    before = {path.name: path.read_bytes() for path in tmp_path.iterdir()}
    project_lock = fetcher.project_lock
    held = []

    @contextmanager
    def observe_lock(project, *, write=True):
        with project_lock(project, write=write):
            held.append(write)
            try:
                yield
            finally:
                held.pop()

    def respond(request):
        assert held == [not dry_run]
        if failure == "interrupt":
            return httpx.Response(200, stream=BrokenStream(b"da", "", error=KeyboardInterrupt))
        return reply(b"", status=404)

    monkeypatch.setattr(fetcher, "project_lock", observe_lock)
    client_for(monkeypatch, respond)
    args = [*command, OUT, URL]
    if dry_run:
        args.append("--dry-run")
    assert cli.main(args) == code
    assert capsys.readouterr().out == ""
    assert not held
    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == before


@pytest.mark.parametrize("mode", ["write", "dry-run", "same-source"])
@pytest.mark.parametrize("changed", ["mona.toml", "mona.lock"])
def test_replace_verify_detects_project_edit_during_transfer(tmp_path, monkeypatch, capsys, mode, changed):
    wire = b"data"
    command = replace_command(tmp_path, wire, same_source=mode == "same-source")
    path = tmp_path / changed
    external = tmp_path / "external"
    expected = path.read_bytes()
    if changed == "mona.toml":
        expected += b"# external edit\n"
    external.write_bytes(expected)
    manifest_path = tmp_path / "mona.toml"
    manifest_before = manifest_path.read_bytes()

    def respond(request):
        external.replace(path)
        return reply(wire)

    client_for(monkeypatch, respond)
    args = [*command, OUT, URL]
    if mode == "dry-run":
        args.append("--dry-run")
    assert cli.main(args) == 1
    stdout, stderr = capsys.readouterr()
    assert "project files changed" in stderr
    assert stdout == ""
    assert manifest_path.read_bytes() == (expected if changed == "mona.toml" else manifest_before)
    assert path.read_bytes() == expected
    assert {path.name for path in tmp_path.iterdir()} == {"mona.toml", "mona.lock"}


def test_replace_verify_selects_and_streams_archive_member(tmp_path, monkeypatch, capsys):
    wire = b"data"
    command = replace_command(tmp_path, wire)
    record_uri = "https://zenodo.org/api/records/1256592"
    member = "selected.txt"
    requests = []

    def respond(request):
        url = str(request.url)
        if url == record_uri:
            return httpx.Response(200, json={"id": 1256592})
        if url == f"{record_uri}/files":
            return httpx.Response(200, json={"entries": [
                {"key": member, "status": "completed", "links": {"content": URL}},
                {"key": "other.txt", "status": "completed", "links": {"content": f"{URL}/other"}},
            ]})
        assert url == URL
        requests.append(url)
        return reply(wire)

    client_for(monkeypatch, respond)
    assert cli.main([*command, OUT, "zenodo:1256592", "--file", member]) == 0
    assert capsys.readouterr().out == f"out\n{OUT}\n"
    assert requests == [URL]
    assert models.loads_manifest((tmp_path / "mona.toml").read_bytes()) == {
        OUT: {"kind": "zenodo", "record": "1256592", "member": member},
    }
    assert not (tmp_path / OUT).exists()


def test_range_restarts_on_changed_redirect_url(tmp_path, monkeypatch, capsys, clock):
    wire = b"actual content"
    redirects = []
    received = []
    secret = "redirect-signature"

    def respond(request):
        if request.url.host == "example.org":
            redirects.append(request.headers.get("Range"))
            return httpx.Response(302, headers={"Location": f"https://cdn.example.org/path?sig={secret}-{len(redirects)}"})
        received.append(request.url.params["sig"])
        if len(received) == 1:
            return httpx.Response(200, stream=BrokenStream(b"wrong!", "disconnect"), headers={"ETag": ETAG})
        if len(received) == 2:
            return reply(wire[6:], status=206, headers={"ETag": ETAG, "Content-Range": f"bytes 6-13/{len(wire)}"})
        return reply(wire)

    client_for(monkeypatch, respond)
    assert cli.main(sync_command(tmp_path, wire, checksum=False)) == 0
    assert redirects == [None, "bytes=6-", None]
    assert received == [f"{secret}-{i}" for i in range(1, 4)]
    assert secret not in (tmp_path / "mona.toml").read_text()
    assert_locked(tmp_path, wire, capsys)


@pytest.mark.parametrize("status", [429, 502, 503, 504])
@pytest.mark.parametrize("success", [True, False])
def test_retry_status_recovers_or_exhausts_without_leaking_redirect(tmp_path, monkeypatch, capsys, clock, status, success):
    wire = b""
    signed = "https://user-secret:password-secret@cdn.example.org/private-path-secret?token=query-secret"
    requests = []

    def respond(request):
        if request.url.host == "example.org":
            return httpx.Response(302, headers={"Location": signed})
        requests.append(request.url)
        assert request.extensions["timeout"] == {"connect": 30.0, "read": 60.0, "write": 60.0, "pool": 30.0}
        if success and len(requests) == 2:
            return reply(wire, headers={"Content-Length": "0"})
        return reply(b"", status=status, headers={"Retry-After": "2"})

    client_for(monkeypatch, respond)
    args = sync_command(tmp_path, wire)
    if success:
        assert cli.main(args) == 0
        assert_locked(tmp_path, wire, capsys)
        assert len(requests) == 2
        assert clock.delays == [2.0]
    else:
        old_lock = b'{"lock_version": 6, "files": {}}\n'
        (tmp_path / "mona.lock").write_bytes(old_lock)
        assert cli.main(args) == 1
        stdout, stderr = capsys.readouterr()
        assert stdout == ""
        assert f"HTTP status {status}" in stderr
        assert all(secret not in stderr for secret in ("user-secret", "password-secret", "private-path-secret", "query-secret"))
        assert not (tmp_path / OUT).exists()
        assert not list(tmp_path.rglob(".mona-stage-*"))
        assert (tmp_path / "mona.lock").read_bytes() == old_lock
        assert len(requests) == http.RETRIES + 1
        assert clock.delays == [2.0] * http.RETRIES
    assert all(request.params["token"] == "query-secret" for request in requests)
    assert "secret" not in (tmp_path / "mona.toml").read_text()


@pytest.mark.parametrize("status", [401, 403, 404, 410])
def test_permanent_status_does_not_retry(tmp_path, monkeypatch, capsys, clock, status):
    requests = []

    def respond(request):
        requests.append(request.url)
        return reply(b"", status=status)

    client_for(monkeypatch, respond)
    assert cli.main(sync_command(tmp_path, b"")) == 1
    assert f"HTTP status {status}" in capsys.readouterr().err
    assert len(requests) == 1 and not clock.delays
    assert list(tmp_path.iterdir()) == [tmp_path / "mona.toml"]


def test_local_write_error_does_not_retry(monkeypatch, clock):
    requests = []

    def respond(request):
        requests.append(request.url)
        return reply(b"data")

    def write(_):
        raise OSError("disk full")

    client_for(monkeypatch, respond)
    with pytest.raises(OSError, match="disk full"):
        fetcher._http(URL, write, None, stop=None, retry=http.RetryPolicy())
    assert len(requests) == 1 and not clock.delays


def test_metadata_429_cools_transfer_to_same_host_only(monkeypatch, clock):
    requests = []
    retry = http.RetryPolicy()

    def respond(request):
        requests.append((request.url.host, request.url.path, clock.now))
        if request.url.path == "/catalog":
            return reply(b"", status=429, headers={"Retry-After": "2"})
        return reply(b"data")

    client_for(monkeypatch, respond)
    with http.MetadataClient(retry=retry) as metadata:
        with pytest.raises(httpx.HTTPStatusError, match="429"):
            metadata.get("https://example.org/catalog")

        def transfer(url):
            received = bytearray()
            fetcher._http(url, received.extend, received.clear, stop=None, retry=retry)
            assert received == b"data"

        transfer("https://other.org/file")
        transfer("https://example.org/file")

    assert requests == [
        ("example.org", "/catalog", 0.0),
        ("example.org", "/catalog", 2.0),
        ("example.org", "/catalog", 4.0),
        ("example.org", "/catalog", 6.0),
        ("other.org", "/file", 6.0),
        ("example.org", "/file", 8.0),
    ]
    assert clock.delays == [2.0] * 4


@pytest.mark.parametrize(("header", "delay"), [
    ("Thu, 01 Jan 1970 00:00:09 GMT", 9.0),
    ("Wed, 31 Dec 1969 23:59:59 GMT", 0.25),
    ("NaN", 0.25),
    ("Infinity", 0.25),
    ("9" * 310, 0.25),
])
def test_retry_after_date_and_invalid_values(clock, header, delay):
    retry = http.RetryPolicy()
    response = httpx.Response(429, request=httpx.Request("GET", URL), headers={"Retry-After": header})
    retry.delay(0, response)
    retry.wait("example.org")
    assert clock.delays == [delay]
