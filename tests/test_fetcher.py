import gzip
import hashlib
import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from mona import fetcher
from mona.models import DataError, SpecError


def distribution(name, data, *, extract=False, checksum=True, package="genome"):
    path = name.removesuffix(".gz").removesuffix(".bgz") if extract else name
    file = {
        "filename": name,
        "path": f"{package}/{path}",
        "url": f"https://public.example/{name}",
        "size_bytes": len(data),
        "extract": extract,
    }
    if checksum:
        file["checksum"] = "md5:" + hashlib.md5(data).hexdigest()
    return file


def locked(*files, name="genome"):
    return {
        "packages": [
            {
                "name": name,
                "provider": "ensembl",
                "category": "reference",
                "files": list(files),
            }
        ]
    }


@pytest.fixture
def aria(monkeypatch):
    payloads = {}
    calls = []

    def run(args, **kwargs):
        options = dict(arg[2:].split("=", 1) for arg in args[1:])
        listing = Path(options["input-file"])
        directory = Path(options["dir"])
        assert directory in listing.parents
        lines = listing.read_text().splitlines()
        assert len(lines) % 2 == 0
        targets = []
        for url, out in zip(lines[::2], lines[1::2]):
            assert out.startswith("  out=")
            target = directory / out.removeprefix("  out=")
            targets.append(target)
            target.write_bytes(payloads[url])
            Path(str(target) + ".aria2").unlink(missing_ok=True)
        calls.append((args, targets))

    monkeypatch.setattr(fetcher.subprocess, "run", run)
    return payloads, calls


@pytest.mark.parametrize("extract", [False, True])
def test_multi_member_and_skip_same_size_changes(tmp_path, aria, extract):
    contents = b"first member" + b"another"
    wire = gzip.compress(b"first member") + gzip.compress(b"another")
    file = distribution("multimember.fa.bgz", wire, extract=extract, checksum=False)
    files, calls = aria
    files[file["url"]] = wire
    lock = locked(file)
    fetcher.install(lock, tmp_path, jobs=3)
    final = tmp_path / file["path"]
    assert final.read_bytes() == (contents if extract else wire)
    args, targets = calls[0]
    assert {target.parent for target in targets} == {tmp_path / ".tmp"}
    assert {
        "--max-concurrent-downloads=3",
        "--max-connection-per-server=2",
        "--split=2",
        "--continue=true",
        "--max-tries=5",
        "--retry-wait=3",
        "--auto-file-renaming=false",
    } <= set(args)
    fetcher.install(lock, tmp_path)
    assert len(calls) == 1
    final.write_bytes(b"x" * final.stat().st_size)
    with pytest.raises(DataError, match="changed") as error:
        fetcher.install(lock, tmp_path)
    assert str(final) in str(error.value)
    assert len(calls) == 1
    assert final.read_bytes() == b"x" * final.stat().st_size
    file["url"] += "?revision=2"
    with pytest.raises(DataError, match="blocks installation"):
        fetcher.install(lock, tmp_path)
    assert len(calls) == 1


@pytest.mark.parametrize(
    "failure", ["header", "crc", "isize", "truncated", "member", "trailer"]
)
def test_bad_gzip_never_overwrites_final(tmp_path, aria, failure):
    wire = bytearray(gzip.compress(b"a chromosome"))
    if failure == "header":
        wire = bytearray()
    elif failure == "crc":
        wire[-8] ^= 0xFF
    elif failure == "isize":
        wire[-4] ^= 0xFF
    elif failure == "truncated":
        del wire[-1:]
    elif failure == "member":
        wire.extend(gzip.compress(b"second member")[:-1])
    else:
        wire.extend(b"invalid")
    file = distribution("test.fa.gz", wire, extract=True)
    installed = gzip.compress(b"installed release")
    original = distribution("prior.fa.gz", installed, extract=True)
    files, _ = aria
    files[original["url"]] = installed
    fetcher.install(locked(original), tmp_path)
    final = tmp_path / original["path"]
    files[file["url"]] = wire
    with pytest.raises(DataError, match="gzip"):
        fetcher.install(locked(file), tmp_path)
    assert final.read_bytes() == b"installed release"
    assert not (tmp_path / file["path"]).exists()
    assert not list((tmp_path / ".tmp").glob("*.download"))
    assert not list((tmp_path / ".tmp").glob("*.expanded"))


def test_bsd_blocks_and_published_digest(tmp_path, aria):
    wire = bytes(range(256)) * 4 + b"x"
    # Independent reference produced with Unix sum -r.
    file = distribution("chromosome", wire)
    file["checksum"] = "bsd:01144:2"
    files, _ = aria
    files[file["url"]] = wire
    fetcher.install(locked(file), tmp_path)
    assert (tmp_path / file["path"]).read_bytes() == wire
    for checksum in ["bsd:01144:1", "bsd:01145:2", "sha256:" + "0" * 64]:
        file["checksum"] = checksum
        with pytest.raises(DataError, match="Checksum mismatch"):
            fetcher.install(locked(file), tmp_path)
    file["checksum"] = "sha256:" + hashlib.sha256(wire).hexdigest()
    file["size_bytes"] -= 1
    with pytest.raises(DataError, match="Size mismatch"):
        fetcher.install(locked(file), tmp_path)


def test_retains_and_reports_stale_files_and_packages(tmp_path, aria, capsys):
    a = distribution("a", b"a")
    b = distribution("b", b"b")
    c = distribution("c", b"c")
    d = distribution("d", b"d")
    payloads, calls = aria
    payloads.update({f["url"]: f["filename"].encode() for f in [a, b, c, d]})
    fetcher.install(locked(a, b), tmp_path)
    unrelated = tmp_path / "genome" / "notes"
    unrelated.write_text("local")
    (tmp_path / b["path"]).write_bytes(b"edited")
    payloads[d["url"]] = b"!"
    with pytest.raises(DataError, match="Checksum mismatch"):
        fetcher.install(locked(a, c, d), tmp_path)
    assert (tmp_path / b["path"]).exists()
    assert not (tmp_path / c["path"]).exists()
    payloads[d["url"]] = b"d"
    fetcher.install(locked(a, c, d), tmp_path)
    assert len(calls[-1][1]) == 1  # c was staged before d failed.
    assert (tmp_path / b["path"]).read_bytes() == b"edited"
    assert str(tmp_path / b["path"]) in capsys.readouterr().err
    fetcher.install({"packages": []}, tmp_path)
    assert str(tmp_path / "genome") in capsys.readouterr().err
    assert (tmp_path / b["path"]).read_bytes() == b"edited"
    assert unrelated.read_text() == "local"


def test_only_and_symlink_protection(tmp_path, aria):
    selected = distribution("a", b"a")
    other = distribution("b", b"b", package="reads")
    lock = locked(selected)
    lock["packages"].extend(locked(other, name="reads")["packages"])
    payloads, calls = aria
    payloads[selected["url"]] = b"a"
    fetcher.install(lock, tmp_path, only={"genome"})
    assert not (tmp_path / other["path"]).exists()
    with pytest.raises(SpecError):
        fetcher.install(lock, tmp_path, only={"missing"})
    (tmp_path / "reads").symlink_to(tmp_path / "genome")
    with pytest.raises(DataError, match="symbolic"):
        fetcher.install(lock, tmp_path, only={"reads"})
    assert len(calls) == 1


def test_interrupted_aria_file_reuses_control_and_staging_path(
    tmp_path, aria, monkeypatch
):
    payloads, _ = aria
    file = distribution("test", b"complete")
    payloads[file["url"]] = b"complete"
    transfer = fetcher.subprocess.run
    paths = []

    def interrupt_first(args, **kwargs):
        options = dict(arg[2:].split("=", 1) for arg in args[1:])
        output = (
            Path(options["dir"])
            / Path(options["input-file"]).read_text().split("  out=")[1].strip()
        )
        paths.append(output)
        control = Path(str(output) + ".aria2")
        if len(paths) == 1:
            output.write_bytes(b"comp")
            control.write_bytes(b"aria2 checkpoint")
            raise subprocess.CalledProcessError(1, args)
        assert output.read_bytes() == b"comp"
        assert control.exists()
        return transfer(args, **kwargs)

    monkeypatch.setattr(fetcher.subprocess, "run", interrupt_first)
    with pytest.raises(DataError, match="aria2c"):
        fetcher.install(locked(file), tmp_path)
    fetcher.install(locked(file), tmp_path)
    assert paths[0] == paths[1]
    assert (tmp_path / file["path"]).read_bytes() == b"complete"


def test_concurrent_install_downloads_once(tmp_path, aria):
    from concurrent.futures import ThreadPoolExecutor

    file = distribution("test", b"complete")
    payloads, calls = aria
    payloads[file["url"]] = b"complete"
    with ThreadPoolExecutor(2) as pool:
        requests = [
            pool.submit(fetcher.install, locked(file), tmp_path) for _ in range(2)
        ]
        for request in requests:
            request.result()
    assert len(calls) == 1


def test_sdl_resolution_only_at_transfer(tmp_path, aria, monkeypatch):
    from mona.providers import reads

    file = distribution("run.sra", b"sra")
    file.update(url="sdl://SRR1", run="SRR1")
    signed = "https://public.example/run?signature=temporary"
    resolved = []

    def fresh(run, item):
        resolved.append((run, item["url"]))
        return signed

    monkeypatch.setattr(reads, "fresh_sdl_url", fresh)
    payloads, _ = aria
    payloads[signed] = b"sra"
    for _ in range(2):
        fetcher.install(locked(file), tmp_path)
    assert resolved == [("SRR1", "sdl://SRR1")]
    assert all(
        "signature=" not in path.read_text()
        for path in (tmp_path / ".tmp").glob("*.json")
    )


@pytest.mark.skipif(
    not shutil.which("aria2c"), reason="aria2c executable not installed"
)
def test_real_aria_http_range_resume(tmp_path):
    sequence = b"A" * (4 * 1024 * 1024)
    wire = gzip.compress(sequence, compresslevel=0)
    received = 2 * 1024 * 1024
    requests = []
    available = False

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            header = self.headers.get("Range")
            requests.append((available, header))
            if len(requests) == 1:
                self.send_response(200)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(len(wire)))
                self.end_headers()
                self.wfile.write(wire[:received])
                return
            if not available:
                self.send_error(404)
                return
            start, end = 0, len(wire) - 1
            if header:
                first, last = header.removeprefix("bytes=").split("-")
                start = int(first)
                if last:
                    end = int(last)
            self.send_response(206 if header else 200)
            self.send_header("Accept-Ranges", "bytes")
            if header:
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(wire)}")
            self.send_header("Content-Length", str(end - start + 1))
            self.end_headers()
            try:
                self.wfile.write(wire[start : end + 1])
            except (BrokenPipeError, ConnectionResetError):
                # aria2 closes its initial request when it resumes a known range.
                pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            file = distribution("sequence.fa.gz", wire, extract=True)
            file["url"] = f"http://127.0.0.1:{server.server_port}/sequence.fa.gz"
            with pytest.raises(DataError, match="aria2c"):
                fetcher.install(locked(file), tmp_path)
            assert list((tmp_path / ".tmp").glob("*.aria2"))
            assert not (tmp_path / file["path"]).exists()
            available = True
            fetcher.install(locked(file), tmp_path)
            assert any(
                ok and h and h.startswith(f"bytes={received}-") for ok, h in requests
            )
            assert (tmp_path / file["path"]).read_bytes() == sequence
        finally:
            server.shutdown()
            thread.join()


def test_adopt_existing_archive_then_detect_edit(tmp_path, aria):
    wire = b"published bytes"
    file = distribution("sequence.fa.gz", wire)
    payloads, calls = aria
    payloads[file["url"]] = wire
    final = tmp_path / file["path"]
    final.parent.mkdir()
    final.write_bytes(wire)
    fetcher.install(locked(file), tmp_path)
    assert not calls
    final.write_bytes(b"X" * len(wire))
    with pytest.raises(DataError, match="changed"):
        fetcher.install(locked(file), tmp_path)
    assert not calls
    assert final.read_bytes() == b"X" * len(wire)


def test_update_between_file_and_directory(tmp_path, aria):
    flat = distribution("catalog", b"table")
    nested = distribution("table", b"data")
    nested["path"] = "genome/catalog/table"
    payloads, _ = aria
    payloads.update({flat["url"]: b"table", nested["url"]: b"data"})
    fetcher.install(locked(flat), tmp_path)
    with pytest.raises(DataError, match="catalog"):
        fetcher.install(locked(nested), tmp_path)
    assert (tmp_path / flat["path"]).read_bytes() == b"table"
    (tmp_path / flat["path"]).unlink()
    fetcher.install(locked(nested), tmp_path)
    assert (tmp_path / nested["path"]).read_bytes() == b"data"
    notes = tmp_path / "genome/catalog/local"
    notes.write_text("local data")
    with pytest.raises(DataError, match="Existing"):
        fetcher.install(locked(flat), tmp_path)
    assert notes.read_text() == "local data"
    assert (tmp_path / nested["path"]).read_bytes() == b"data"
    notes.unlink()
    with pytest.raises(DataError, match="catalog"):
        fetcher.install(locked(flat), tmp_path)
    assert (tmp_path / nested["path"]).read_bytes() == b"data"


def test_same_basename_across_packages(tmp_path, aria):
    a = distribution("chr.fa", b"A")
    b = distribution("chr.fa", b"T", package="another")
    b["url"] = "https://public.example/another/chr.fa"
    lock = locked(a)
    lock["packages"].extend(locked(b, name="another")["packages"])
    payloads, calls = aria
    payloads.update({a["url"]: b"A", b["url"]: b"T"})
    fetcher.install(lock, tmp_path)
    assert len(calls) == 1
    assert len(set(calls[0][1])) == 2
    assert (tmp_path / a["path"]).read_bytes() == b"A"
    assert (tmp_path / b["path"]).read_bytes() == b"T"


@pytest.mark.parametrize("case", ["different-bytes", "different-size", "size-only", "extracted"])
def test_unmanaged_destination_requires_published_checksum_match(tmp_path, aria, case):
    output = b"existing"
    wire = gzip.compress(output) if case == "extracted" else output
    file = distribution("input.gz", wire, checksum=case != "size-only", extract=case == "extracted")
    if case == "different-bytes":
        output = b"X" * len(wire)
    if case == "different-size":
        file["size_bytes"] += 1
    final = tmp_path / file["path"]
    final.parent.mkdir()
    final.write_bytes(output)
    pending = distribution("pending", b"ok")
    _, calls = aria
    with pytest.raises(DataError, match="Existing") as error:
        fetcher.install(locked(pending, file), tmp_path)
    assert str(final) in str(error.value)
    assert not calls
    assert final.read_bytes() == output
    assert not (tmp_path / pending["path"]).exists()
    assert not list((tmp_path / ".tmp").glob("*.json"))


@pytest.mark.parametrize("after_preflight", [False, True], ids=["during-transfer", "at-publication"])
def test_file_appearing_after_initial_check_survives(tmp_path, aria, monkeypatch, after_preflight):
    file = distribution("sequence.fa", b"download")
    payloads, calls = aria
    payloads[file["url"]] = b"download"
    final = tmp_path / file["path"]
    final.parent.mkdir()
    owner = os if after_preflight else fetcher
    operation = "link" if after_preflight else "_transfer"
    original = getattr(owner, operation)

    def occupy(*args, **kwargs):
        final.write_bytes(b"local")
        return original(*args, **kwargs)

    monkeypatch.setattr(owner, operation, occupy)
    with pytest.raises(DataError, match="Existing") as error:
        fetcher.install(locked(file), tmp_path)
    assert str(final) in str(error.value)
    assert final.read_bytes() == b"local"
    assert len(calls) == 1
    with pytest.raises(DataError):
        fetcher.install(locked(file), tmp_path)
    assert final.read_bytes() == b"local"


def test_existing_aliases_cannot_claim_one_file_twice(tmp_path, aria):
    one = distribution("SEQ", b"A")
    two = distribution("seq", b"T")
    first, second = (tmp_path / f["path"] for f in (one, two))
    first.parent.mkdir()
    first.write_bytes(b"A")
    if not second.exists():  # Exercise the same-file guard on case-sensitive CI.
        os.link(first, second)
    with pytest.raises(DataError, match="share a file") as error:
        fetcher.install(locked(one, two), tmp_path)
    assert str(first) in str(error.value) and str(second) in str(error.value)
    assert second.read_bytes() == first.read_bytes() == b"A"
    assert not aria[1]
    assert not list((tmp_path / ".tmp").glob("*.json"))


def test_install_reports_unmanaged_collision(tmp_path, monkeypatch, capsys, aria):
    from mona import cli
    from mona.models import dump_lock

    file = distribution("seq.fa", b"locked")
    lock = locked(file)
    lock.update(lock_version=1, directory="data")
    lock["packages"][0]["spec"] = {"provider": "ensembl"}
    monkeypatch.chdir(tmp_path)
    Path("mona.toml").write_text('version = 1\ndirectory = "data"\n[reference.genome]\nprovider = "ensembl"\n')
    Path("mona.lock").write_text(dump_lock(lock))
    final = tmp_path / "data" / file["path"]
    final.parent.mkdir(parents=True)
    final.write_bytes(b"mine!!")

    assert cli.main(["install"]) == 1
    captured = capsys.readouterr()
    assert str(final) in captured.err
    assert captured.out == ""
    assert final.read_bytes() == b"mine!!"
    assert not aria[1]


@pytest.mark.parametrize("extract", [False, True])
def test_partial_publication_recovers_after_late_collision(tmp_path, aria, monkeypatch, extract):
    payload = b"reference"
    wire = gzip.compress(payload) if extract else payload
    first = distribution("first.gz", wire, checksum=False, extract=extract)
    second = distribution("second", b"locked")
    blobs, calls = aria
    blobs.update({first["url"]: wire, second["url"]: b"locked"})
    lock = locked(first, second)
    local = tmp_path / second["path"]
    link = os.link

    def compete(source, target):
        if target == local:
            assert (tmp_path / first["path"]).read_bytes() == payload
            local.write_bytes(b"mine")
        return link(source, target)

    with monkeypatch.context() as context:
        context.setattr(os, "link", compete)
        with pytest.raises(DataError, match="Existing"):
            fetcher.install(lock, tmp_path)
    assert local.read_bytes() == b"mine"
    assert (tmp_path / first["path"]).read_bytes() == payload
    with pytest.raises(DataError, match="changed"):
        fetcher.install(lock, tmp_path)
    assert local.read_bytes() == b"mine"
    local.unlink()
    fetcher.install(lock, tmp_path)
    assert (tmp_path / first["path"]).read_bytes() == payload
    assert local.read_bytes() == b"locked"
    assert len(calls) == 1

@pytest.mark.parametrize("boundary", ["receipt", "link", "after-link"])
def test_retry_extracted_file_at_publication_boundaries(tmp_path, aria, monkeypatch, boundary):
    payload = b"reference"
    wire = gzip.compress(payload)
    file = distribution("genes.gz", wire, extract=True, checksum=False)
    lock = locked(file)
    blobs, calls = aria
    blobs[file["url"]] = wire
    final = tmp_path / file["path"]
    link = os.link

    def fail(*args):
        if boundary == "after-link":
            link(*args)
        raise OSError("simulated interruption")

    with monkeypatch.context() as patch:
        if boundary == "receipt":
            patch.setattr(fetcher, "_write_receipt", fail)
        else:
            patch.setattr(os, "link", fail)
        with pytest.raises(DataError, match="simulated interruption"):
            fetcher.install(lock, tmp_path)
    assert final.exists() == (boundary == "after-link")
    fetcher.install(lock, tmp_path)
    assert final.read_bytes() == payload
    assert len(calls) == 1
    assert not list((tmp_path / ".tmp").glob("*.download"))
    assert not list((tmp_path / ".tmp").glob("*.expanded"))
