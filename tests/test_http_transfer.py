import gzip
import hashlib
import json
from types import SimpleNamespace

import httpx
import pytest

from mona import cli, fetcher, http

OUT = "data/file.gz"
URL = "https://example.org/archive"
ETAG = '"original"'


class BrokenStream(httpx.SyncByteStream):
    def __init__(self, prefix, message):
        self.prefix = prefix
        self.message = message

    def __iter__(self):
        yield self.prefix
        raise httpx.ReadError(self.message)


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
