"""Acceptance tests for sharing a project and restoring distribution bytes."""

import base64
import csv
import gzip
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Lock, Thread

import httpx
import pytest


@dataclass(frozen=True)
class Response:
    body: bytes = b""
    status: int = 200
    size: int | None = None
    started: Event | None = None
    release: Event | None = None
    headers: tuple[tuple[str, str], ...] = ()


class Archive:
    def __init__(self):
        self.routes = {}
        self.head_routes = {}
        self._requests = Counter()
        self._mutex = Lock()

    def requests(self):
        with self._mutex:
            return self._requests.copy()

    def payloads(self):
        return Counter({key: count for key, count in self.requests().items() if key[0] == "GET"})

    def respond(self, handler):
        with self._mutex:
            key = (handler.command, handler.path)
            self._requests[key] += 1
            if handler.command == "HEAD":
                response = self.head_routes.get(handler.path, Response(status=405))
            else:
                response = self.routes.get(handler.path, Response(status=404))
        if response.started is not None:
            response.started.set()
        if response.release is not None:
            response.release.wait(timeout=30)
        handler.send_response(response.status)
        size = len(response.body) if response.size is None else response.size
        handler.send_header("Content-Length", str(size))
        for name, value in response.headers:
            handler.send_header(name, value)
        handler.end_headers()
        if handler.command == "GET":
            try:
                handler.wfile.write(response.body)
            except (BrokenPipeError, ConnectionResetError):
                pass


@pytest.fixture(autouse=True)
def isolated_metadata_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("MONA_CACHE_DIR", str(tmp_path / "metadata-cache"))


@pytest.fixture
def archive():
    if not shutil.which("aria2c"):
        pytest.skip("aria2c executable not installed")
    source = Archive()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            source.respond(self)

        do_HEAD = do_GET

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        source.base = f"http://127.0.0.1:{server.server_port}"
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            yield source
        finally:
            server.shutdown()
            thread.join()


def _command(*args):
    # Run the package entry point with the same interpreter as the test suite.
    return [sys.executable, "-c", "from mona.cli import main; raise SystemExit(main())", *args]


def _environment(env=None):
    package = importlib.util.find_spec("mona")
    return dict(os.environ if env is None else env, PYTHONPATH=str(Path(package.origin).resolve().parents[1]))


def _run(directory, *args, code=0, env=None):
    result = subprocess.run(
        _command(*args), cwd=directory, encoding="utf-8", capture_output=True, timeout=45,
        env=_environment(env),
    )
    _expect(result, code)
    return result


def _expect(result, code):
    assert result.returncode == code, (result.args, result.stdout, result.stderr)


def _wait(process, code):
    stdout, stderr = process.communicate(timeout=45)
    result = subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)
    _expect(result, code)
    return result


@contextmanager
def _spawn(directory, *args):
    with subprocess.Popen(
        _command(*args), cwd=directory, encoding="utf-8", stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=_environment(),
    ) as process:
        try:
            yield process
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=5)


def _tsv(stdout, fields):
    reader = csv.DictReader(stdout.splitlines(), delimiter="\t")
    assert reader.fieldnames == fields.split()
    return list(reader)


def _lock(project):
    lock = json.loads((project / "mona.lock").read_bytes())
    assert lock["lock_version"] == 3
    return lock["datasets"]


def _record(project, name):
    return _lock(project)[name]["files"][0]


def _state(path):
    info = path.stat()
    return (info.st_ino, info.st_mtime_ns, path.read_bytes())


def _sha(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _md5(data):
    return "md5:" + hashlib.md5(data, usedforsecurity=False).hexdigest()


def _snapshot(project):
    return {path.relative_to(project): _state(path) for path in project.rglob("*") if path.is_file()}


def test_mixed_input_handoff_from_same_git_revision(tmp_path, archive, monkeypatch, capsys):
    from mona import cli
    from mona.http import MetadataClient
    from mona.providers import ncbi, reads

    if not shutil.which("git"):
        pytest.skip("git executable not installed")

    def git(project, *args):
        result = subprocess.run(["git", *args], cwd=project, capture_output=True, text=True, timeout=20)
        _expect(result, 0)
        return result.stdout.strip()

    def invoke(*args, code=0):
        status = cli.main(list(args))
        output = capsys.readouterr()
        assert status == code, (args, output.out, output.err)
        return output

    def fastq(sample):
        return gzip.compress(f"@{sample}\nACGT\n+\nIIII\n".encode(), mtime=0)

    assembly = "GCF_002263795.3"
    distribution = f"{assembly}_ARS-UCD2.0"
    reference_member = f"{distribution}_genomic.fna.gz"
    ref_parent = "/refseq/GCF/002/263/795/"
    ref_directory = f"{ref_parent}{distribution}/"
    ref_remote = ref_directory + reference_member
    ref_data = gzip.compress(b">chr1\nACGT\n", mtime=0)
    url_remote = "/release/v1/targets.bed.gz"
    url_data = gzip.compress(b"chr1\t0\t4\n", mtime=0)
    read_paths = {
        "ERR1": ["/ena/ERR1_1.fastq.gz", "/ena/ERR1_2.fastq.gz"],
        "ERR2": ["/ena/ERR2.fastq.gz"],
        "ERR3": ["/ena/new/ERR3.fastq.gz"],
    }
    read_payloads = {path: fastq(path) for paths in read_paths.values() for path in paths}
    remote_payloads = {ref_remote: ref_data, url_remote: url_data, **read_payloads}
    archive.routes.update({path: Response(data) for path, data in remote_payloads.items()})
    original_https = reads._https
    monkeypatch.setattr(reads, "_https", lambda url: url if url.startswith(archive.base + "/") else original_https(url))
    monkeypatch.setattr(ncbi, "FTP", archive.base + "/refseq")

    def ena_row(run, *, reverse=False):
        paths = read_paths[run][::-1] if reverse else read_paths[run]
        return {
            "run_accession": run,
            "experiment_accession": "ERX1",
            "fastq_ftp": ";".join(archive.base + path for path in paths),
            "fastq_bytes": ";".join(str(len(read_payloads[path])) for path in paths),
            "fastq_md5": ";".join(_md5(read_payloads[path]).removeprefix("md5:") for path in paths),
        }

    metadata_requests = []
    study_runs = ["ERR1", "ERR2"]
    reverse_members = False
    study_unavailable = False

    def metadata(request):
        metadata_requests.append((request.method, request.url))
        url = str(request.url.copy_with(query=None))
        if request.method == "HEAD":
            assert url in {archive.base + ref_remote, archive.base + url_remote}
            return httpx.Response(200, headers={"Content-Length": str(len(remote_payloads[request.url.path]))})
        assert request.method == "GET"
        if url == f"{ncbi.API}/accession/{assembly}/dataset_report":
            return httpx.Response(200, json={"reports": [{"accession": assembly}]})
        if url == archive.base + ref_parent:
            return httpx.Response(200, text=f'<a href="{distribution}/">assembly</a>')
        if url == archive.base + ref_directory:
            return httpx.Response(200, text=f'<a href="{reference_member}">genome</a>'
                                  '<a href="md5checksums.txt">checksums</a>')
        if url == archive.base + ref_directory + "md5checksums.txt":
            return httpx.Response(200, text=f"{_md5(ref_data)[4:]}  ./{reference_member}\n")
        if url == reads.ENA:
            assert request.url.params["accession"] == "ERP1"
            if study_unavailable:
                return httpx.Response(503)
            return httpx.Response(200, json=[ena_row(run, reverse=reverse_members) for run in study_runs])
        pytest.fail(f"Unexpected archive metadata request: {request.method} {request.url}")

    monkeypatch.setattr(cli, "MetadataClient", lambda **options: MetadataClient(
        transport=httpx.MockTransport(metadata), **options
    ))
    author, reader = tmp_path / "author", tmp_path / "reader"
    author.mkdir()
    monkeypatch.chdir(author)
    invoke("init")
    r1, r2 = "inputs/private_R1.fastq.gz", "inputs/private_R2.fastq.gz"
    local_payloads = {r1: fastq("private R1"), r2: fastq("private R2")}
    (author / "inputs").mkdir()
    for path, data in local_payloads.items():
        (author / path).write_bytes(data)
    with (author / "mona.toml").open("a", encoding="utf-8") as stream:
        stream.write(f'''
[reference.genome]
provider = "ncbi_refseq"
assembly = "{assembly}"
files = ["{reference_member}"]
out = "refs/genome.fna.gz"

[reads.public_reads]
accession = "ERP1"
format = "ena_fastq"
out_dir = "fastq/public"

[url.targets]
url = "{archive.base}{url_remote}"
out = "refs/targets.bed.gz"
checksum = "{_sha(url_data)}"

[local.private_reads]
paths = ["{r1}", "{r2}"]
''')

    invoke("lock")
    assert archive.payloads() == {}
    author_lock = author / "mona.lock"
    locked = _state(author_lock)
    datasets = _lock(author)
    assert datasets["genome"]["resolved"]["assembly"] == assembly
    assert datasets["public_reads"]["spec"]["accession"] == "ERP1"
    assert datasets["public_reads"]["spec"]["format"] == "ena_fastq"
    assert {file["run"] for file in datasets["public_reads"]["files"]} == {"ERR1", "ERR2"}
    assert datasets["targets"]["spec"]["checksum"] == _sha(url_data)
    assert datasets["private_reads"]["spec"]["paths"] == [r1, r2]
    expected = {
        ("genome", "refs/genome.fna.gz"): (ref_data, _md5(ref_data), "provider-published"),
        ("targets", "refs/targets.bed.gz"): (url_data, _sha(url_data), "user-declared"),
        **{("public_reads", f"fastq/public/{run}/{Path(path).name}"):
           (read_payloads[path], _md5(read_payloads[path]), "provider-published")
           for run in study_runs for path in read_paths[run]},
        **{("private_reads", path): (data, _sha(data), "local-measurement") for path, data in local_payloads.items()},
    }
    assert {(name, file["path"]): (file["checksum"], file["checksum_source"])
            for name, dataset in datasets.items() for file in dataset["files"]} == {
        key: (checksum, source) for key, (_, checksum, source) in expected.items()
    }

    # Failed updates and reordering of the same upstream files leave the revision intact.
    author_manifest = _state(author / "mona.toml")
    study_unavailable = True
    assert "503" in invoke("lock", "--refresh", "public_reads", code=1).err
    assert _state(author_lock) == locked
    study_unavailable = False
    rejected_selection = invoke("add", "reference", "--provider", "ncbi_refseq", "--assembly", assembly,
                                "--file", "missing*.gz", "--name", "unavailable", code=2)
    assert "missing*.gz" in rejected_selection.err and _state(author_lock) == locked
    rejected_placement = invoke("add", "url", archive.base + url_remote, "--name", "overlap",
                                "--out", "refs/genome.fna.gz", code=2)
    assert all(value in rejected_placement.err for value in ("overlap", "genome", "refs/genome.fna.gz"))
    assert _state(author_lock) == locked and _state(author / "mona.toml") == author_manifest

    study_runs.reverse()
    reverse_members = True
    metadata_before_refresh = len(metadata_requests)
    invoke("lock", "--refresh", "public_reads")
    assert len(metadata_requests) == metadata_before_refresh + 1
    assert _state(author_lock) == locked
    assert archive.payloads() == {}

    git(author, "init", "--quiet")
    git(author, "add", "mona.toml", "mona.lock")
    git(author, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "Record analysis inputs")
    invoke("install")
    assert _state(author_lock) == locked
    assert git(author, "ls-files").splitlines() == ["mona.lock", "mona.toml"]
    git(tmp_path, "clone", "--quiet", str(author), str(reader))
    assert git(reader, "rev-parse", "HEAD") == git(author, "rev-parse", "HEAD")
    reader_lock = reader / "mona.lock"
    reader_locked = _state(reader_lock)
    assert reader_locked[2] == locked[2]
    monkeypatch.chdir(reader)
    monkeypatch.setenv("MONA_CACHE_DIR", str(tmp_path / "reader-metadata-cache"))
    study_runs.append("ERR3")
    author_requests = archive.payloads()
    expected_requests = Counter({("GET", path): 1 for path in remote_payloads if path not in read_paths["ERR3"]})
    assert author_requests == expected_requests
    handoff_metadata = list(metadata_requests)

    # The receiver can download all public material before either local mate arrives.
    invoke("install", "--only", "genome", "--only", "public_reads", "--only", "targets")
    assert archive.payloads() - author_requests == expected_requests
    assert not (reader / "inputs").exists()
    assert _state(reader_lock) == reader_locked
    missing = invoke("install", code=1)
    assert all(path in missing.err for path in (r1, r2))
    assert _state(reader_lock) == reader_locked

    (reader / "inputs").mkdir()
    bad_r1 = b"different local bytes"
    (reader / r1).write_bytes(bad_r1)
    wrong = _state(reader / r1)
    mismatch = invoke("install", code=1)
    assert all(value in mismatch.err for value in (r1, _sha(local_payloads[r1]), _sha(bad_r1)))
    assert _state(reader / r1) == wrong
    assert archive.payloads() == expected_requests + author_requests

    def forbidden(*args, **kwargs):
        pytest.fail("offline verification opened a metadata client")

    offline_requests = archive.requests()
    with monkeypatch.context() as offline:
        offline.setenv("PATH", "")
        offline.setattr(cli, "MetadataClient", forbidden)
        before_check = _snapshot(reader)
        checked = invoke("install", "--check", code=1)
        assert _tsv(checked.out, "name path status checksum") == [
            dict(name=name, path=path, checksum=checksum,
                 status={r1: "mismatch", r2: "missing"}.get(path, "ok"))
            for (name, path), (_, checksum, _) in sorted(expected.items())
        ]
        assert _snapshot(reader) == before_check
        (reader / r1).unlink()
        (reader / r1).mkdir()
        checked = invoke("install", "--check", "--only", "private_reads", code=1)
        assert _tsv(checked.out, "name path status checksum") == [
            dict(name="private_reads", path=path, status=status, checksum=_sha(local_payloads[path]))
            for path, status in ((r1, "unreadable"), (r2, "missing"))
        ]
        assert (reader / r1).is_dir() and not (reader / r2).exists()
        (reader / r1).rmdir()
    assert archive.requests() == offline_requests

    # Verify a complete plain install, with nothing remote left from the earlier selection.
    for path, data in local_payloads.items():
        (reader / path).write_bytes(data)
    local_before = {path: _state(reader / path) for path in local_payloads}
    for name, path in expected:
        if name != "private_reads":
            (reader / path).unlink()
    invoke("install")
    assert archive.payloads() == Counter({key: 3 for key in expected_requests})
    assert metadata_requests == handoff_metadata
    assert _state(reader_lock) == reader_locked
    assert {path: _state(reader / path) for path in local_payloads} == local_before
    assert not (reader / "fastq/public/ERR3").exists()
    for (_, path), (data, _, _) in expected.items():
        assert _sha((author / path).read_bytes()) == _sha((reader / path).read_bytes()) == _sha(data)

    offline_requests = archive.requests()
    with monkeypatch.context() as offline:
        offline.setenv("PATH", "")
        offline.setattr(cli, "MetadataClient", forbidden)
        before_check = _snapshot(reader)
        checked = invoke("install", "--check")
        assert _tsv(checked.out, "name path status checksum") == [
            dict(name=name, path=path, checksum=checksum, status="ok")
            for (name, path), (_, checksum, _) in sorted(expected.items())
        ]
        assert _snapshot(reader) == before_check
    assert archive.requests() == offline_requests


def test_author_and_reader_workflow_from_nested_directory(tmp_path, archive):
    project = tmp_path / "author"
    nested = project / "workflow" / "rules"
    nested.mkdir(parents=True)
    src = project / "SRX017289"
    src.write_bytes(b"locally supplied bytes")
    wire = gzip.compress(b">chr1\nACTG\n", mtime=0)
    archive.routes["/assembly.fa.gz"] = Response(wire)
    manifest = project / "mona.toml"

    _run(project, "init")
    initial = _state(manifest)
    repeated_init = _run(project, "init")
    assert "mona.toml" in repeated_init.stdout + repeated_init.stderr
    assert _state(manifest) == initial

    _run(nested, "add", "local", "SRX017289", "--name", "local_sample")
    # A manually edited declaration and an add-created declaration share one lock.
    with manifest.open("a", encoding="utf-8") as stream:
        stream.write(f'\n[url.assembly]\nurl = "{archive.base}/assembly.fa.gz"\nout = "ref/genome.fa.gz"\n')
    fields = "name runs files known_bytes unknown_size_files unpinned_files destination"
    rows = _tsv(_run(nested, "lock").stdout, fields)
    assert rows == [
        dict(name="assembly", runs="", files="1", known_bytes="0", unknown_size_files="1",
             unpinned_files="1", destination="ref/genome.fa.gz"),
        dict(name="local_sample", runs="", files="1", known_bytes=str(len(src.read_bytes())),
             unknown_size_files="0", unpinned_files="0", destination="SRX017289"),
    ]
    assert archive.payloads() == {}
    registrations = archive.requests()

    lock = project / "mona.lock"
    pending = _state(lock)
    assert _tsv(_run(nested, "lock").stdout, fields) == rows
    assert _state(lock) == pending and archive.requests() == registrations
    rejected = _run(nested, "install", code=2)
    assert all(s in rejected.stderr for s in ("assembly", "ref/genome.fa.gz", "mona install --pin"))
    assert _state(lock) == pending and archive.requests() == registrations

    # A pinned selected dataset works without aria2c, even if the rest still awaits a digest.
    no_aria2 = dict(os.environ, PATH="")
    _run(nested, "install", "--only", "local_sample", env=no_aria2)
    author_dest = project / "ref/genome.fa.gz"
    author_dest.parent.mkdir()
    author_dest.write_bytes(wire)
    original_destination = _state(author_dest)
    before_check = _snapshot(project)
    check = _run(nested, "install", "--check", "--only", "local_sample", env=no_aria2)
    assert _tsv(check.stdout, "name path status checksum") == [
        dict(name="local_sample", path="SRX017289", status="ok", checksum=_sha(src.read_bytes()))
    ]
    check = _run(nested, "install", "--check", "--only", "assembly", code=1, env=no_aria2)
    assert _tsv(check.stdout, "name path status checksum") == [
        dict(name="assembly", path="ref/genome.fa.gz", status="unpinned", checksum="")
    ]
    assert _snapshot(project) == before_check and archive.requests() == registrations

    _run(nested, "install", "--pin")
    requests = registrations + Counter({("GET", "/assembly.fa.gz"): 1})
    assert archive.requests() == requests
    assert _record(project, "assembly")["checksum"] == _sha(wire)
    assert _record(project, "assembly")["checksum_source"] == "first-acquisition"
    assert _record(project, "assembly")["path"] == "ref/genome.fa.gz"
    assert _state(author_dest) == original_destination
    pinned = _state(lock)
    _run(nested, "install")
    assert archive.requests() == requests and _state(lock) == pinned

    recipient = tmp_path / "reader"
    recipient.mkdir()
    for file in (manifest, lock, src):
        shutil.copy2(file, recipient / file.name)
    reader_lock = recipient / lock.name
    reader_before = _state(reader_lock)
    _run(recipient, "install")
    assert archive.requests() == registrations + Counter({("GET", "/assembly.fa.gz"): 2})
    assert _state(reader_lock) == reader_before
    assert reader_lock.read_bytes() == lock.read_bytes()
    for dataset in _lock(recipient).values():
        for file in dataset["files"]:
            path = file["path"]
            assert _sha((project / path).read_bytes()) == _sha((recipient / path).read_bytes())
    assert (recipient / "ref/genome.fa.gz").read_bytes() == wire

    # Once the locked bytes disappear upstream, a new restore verifies and refuses changed bytes.
    changed = b"x" * len(wire)
    archive.routes["/assembly.fa.gz"] = Response(changed)
    (recipient / "ref/genome.fa.gz").unlink()
    failed = _run(recipient, "install", code=1)
    assert _sha(wire) in failed.stderr and _sha(changed) in failed.stderr
    assert _state(reader_lock) == reader_before
    assert not (recipient / "ref/genome.fa.gz").exists()


def test_lock_repairs_manifest_write_without_lock_write(tmp_path):
    _run(tmp_path, "init")
    (tmp_path / "original.dat").write_bytes(b"original distribution")
    (tmp_path / "new.dat").write_bytes(b"separately supplied")
    args = ("add", "local", "original.dat", "--name", "existing")
    first = _run(tmp_path, *args)
    checked = _snapshot(tmp_path)
    assert _run(tmp_path, *args).stdout == first.stdout
    assert _snapshot(tmp_path) == checked
    original = _record(tmp_path, "existing").copy()

    manifest = tmp_path / "mona.toml"
    with manifest.open("a", encoding="utf-8") as stream:
        stream.write('\n# Written before a stop between project-file replacements.\n[local.pending]\npath = "new.dat"\n')
    (tmp_path / "original.dat").write_bytes(b"changed local input")
    before = _snapshot(tmp_path)
    rejected = _run(tmp_path, "install", "--only", "existing", code=2)
    assert "pending" in rejected.stderr and "mona lock" in rejected.stderr
    rejected = _run(tmp_path, "add", "local", "new.dat", "--name", "pending", code=2)
    assert "pending" in rejected.stderr and "mona lock" in rejected.stderr
    assert _snapshot(tmp_path) == before

    _run(tmp_path, "lock")
    assert _record(tmp_path, "existing") == original
    assert _record(tmp_path, "pending")["checksum"] == _sha(b"separately supplied")
    _run(tmp_path, "install", "--check", "--only", "existing", code=1)
    _run(tmp_path, "lock", "--refresh", "existing")
    _run(tmp_path, "install", "--check")
    assert _record(tmp_path, "existing")["checksum"] == _sha(b"changed local input")


def test_url_refresh_adopts_published_digest_without_downloading_payload(tmp_path, archive):
    remote = "/release.dat"
    source = archive.base + remote

    def publish(data):
        encoded = base64.b64encode(hashlib.sha256(data).digest()).decode("ascii")
        archive.head_routes[remote] = Response(
            size=len(data), headers=(("Repr-Digest", f"sha-256=:{encoded}:"),)
        )
        archive.routes[remote] = Response(data)

    _run(tmp_path, "init")
    publish(b"")
    args = ("add", "url", source, "--name", "release")
    first = _run(tmp_path, *args)
    fields = "name runs files known_bytes unknown_size_files unpinned_files destination"
    assert _tsv(first.stdout, fields) == [
        dict(name="release", runs="", files="1", known_bytes="0", unknown_size_files="0",
             unpinned_files="0", destination="data/release")
    ]
    assert archive.requests() == Counter({("HEAD", remote): 1})
    assert _run(tmp_path, *args).stdout == first.stdout
    assert _run(tmp_path, "lock").stdout == first.stdout
    assert archive.requests() == Counter({("HEAD", remote): 1})

    _run(tmp_path, "install")
    final = tmp_path / _record(tmp_path, "release")["path"]
    assert final.read_bytes() == b""
    installed = _state(final)
    publish(b"next revision")
    _run(tmp_path, "lock", "--refresh", "release")
    assert archive.requests() == Counter({("HEAD", remote): 2, ("GET", remote): 1})
    assert _state(final) == installed
    record = _record(tmp_path, "release")
    assert record["size_bytes"] == len(b"next revision")
    assert record["checksum"] == _sha(b"next revision")
    assert record["checksum_source"] == "provider-published"
    _run(tmp_path, "install", code=1)
    assert archive.requests() == Counter({("HEAD", remote): 2, ("GET", remote): 1})
    assert _state(final) == installed
    final.unlink()
    _run(tmp_path, "install")
    assert final.read_bytes() == b"next revision"


def test_parallel_pin_commits_79_of_100_and_retries_only_failures(tmp_path, archive):
    _run(tmp_path, "init")
    names = [f"item{i:03d}" for i in range(100)]
    payloads = {name: name.encode() + b"\n" for name in names}
    payloads[names[2]] = b""
    release = Event()
    first_two = (Event(), Event())
    for i, name in enumerate(names):
        path = f"/{name}.dat"
        if i < 2:
            archive.routes[path] = Response(payloads[name], started=first_two[i], release=release)
        elif i < 79:
            archive.routes[path] = Response(payloads[name])
    archive.routes[f"/{names[-1]}.dat"] = Response(b"truncated", size=20)
    with (tmp_path / "mona.toml").open("a", encoding="utf-8") as stream:
        for name in names:
            stream.write(f'\n[url.{name}]\nurl = "{archive.base}/{name}.dat"\n')
            if name == names[0]:
                stream.write(f'checksum = "{_md5(payloads[name])}"\n')

    _run(tmp_path, "lock")
    assert archive.payloads() == {}
    declared = _record(tmp_path, names[0])
    assert declared["checksum"] == _md5(payloads[names[0]])
    assert declared["checksum_source"] == "user-declared"
    with _spawn(tmp_path, "install", "--pin", "--jobs", "4") as process:
        try:
            concurrent = all(event.wait(timeout=10) for event in first_two)
        finally:
            release.set()
        partial = _wait(process, 1)
    assert concurrent, "both fixture requests must start before either is allowed to complete"
    entries = _lock(tmp_path)
    for i, name in enumerate(names):
        (file,) = entries[name]["files"]
        final = tmp_path / file["path"]
        if i < 79:
            if name == names[0]:
                assert file == declared
            else:
                assert file["checksum"] == _sha(payloads[name])
                assert file["checksum_source"] == "first-acquisition"
            assert final.read_bytes() == payloads[name]
        else:
            assert "checksum" not in file and "checksum_source" not in file and not final.exists()
            assert name in partial.stderr and file["path"] in partial.stderr

    before = archive.requests()
    for name in names:
        archive.routes[f"/{name}.dat"] = Response(payloads[name])
    _run(tmp_path, "install", "--pin", "--jobs", "4")
    assert archive.requests() - before == Counter({("GET", f"/{name}.dat"): 1 for name in names[79:]})
    assert {name: dataset for name, dataset in _lock(tmp_path).items() if name in names[:79]} == {
        name: entries[name] for name in names[:79]
    }
    _run(tmp_path, "install", "--check")


def test_concurrent_pins_and_conflict_recovery(tmp_path, archive):
    _run(tmp_path, "init")
    started, release = Event(), Event()
    source = b"verified source"
    conflict = b"another process created this destination"
    archive.routes["/competing.gz"] = Response(source, started=started, release=release)
    archive.routes["/unrelated.gz"] = Response(b"unrelated distribution")
    for name in ("competing", "unrelated", "unselected"):
        _run(tmp_path, "add", "url", f"{archive.base}/{name}.gz", "--name", name)
    assert archive.payloads() == {}
    registrations = archive.requests()
    dest = tmp_path / _record(tmp_path, "competing")["path"]

    with _spawn(tmp_path, "install", "--pin", "--only", "competing") as first:
        try:
            assert started.wait(timeout=10), "first downloader did not reach the source"
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(conflict)
            with _spawn(tmp_path, "install", "--pin", "--only", "unrelated") as second:
                release.set()
                failed = _wait(first, 1)
                _wait(second, 0)
        finally:
            release.set()
    relpath = str(dest.relative_to(tmp_path))
    assert all(s in failed.stderr for s in (relpath, _sha(source), _sha(conflict)))
    assert dest.read_bytes() == conflict
    assert _record(tmp_path, "competing")["checksum"] == _sha(source)
    assert _record(tmp_path, "unrelated")["checksum"] == _sha(b"unrelated distribution")
    assert "checksum" not in _record(tmp_path, "unselected")
    requests = registrations + Counter({("GET", "/competing.gz"): 1, ("GET", "/unrelated.gz"): 1})
    assert archive.requests() == requests

    dest.rename(dest.with_suffix(".saved"))
    pinned = _state(tmp_path / "mona.lock")
    _run(tmp_path, "install", "--only", "competing")
    assert archive.requests() == requests and _state(tmp_path / "mona.lock") == pinned
    assert dest.read_bytes() == source
    assert dest.with_suffix(".saved").read_bytes() == conflict

    # Even a missing pinned remote file cannot start before the entire chosen set passes preflight.
    dest.unlink()
    rejected = _run(tmp_path, "install", "--only", "competing", "--only", "unselected", code=2)
    assert "unselected" in rejected.stderr and _record(tmp_path, "unselected")["path"] in rejected.stderr
    assert not dest.exists() and archive.requests() == requests
    assert _state(tmp_path / "mona.lock") == pinned


def test_reads_renew_exact_members_without_reselecting_the_study(tmp_path, archive, monkeypatch, capsys):
    from mona import cli
    from mona.http import MetadataClient
    from mona.providers import reads

    monkeypatch.chdir(tmp_path)
    original_https = reads._https
    # Keep loopback fixtures HTTP while exercising the archive URL validation and lookup logic.
    monkeypatch.setattr(reads, "_https", lambda url: url if url.startswith(archive.base + "/") else original_https(url))

    moving = "ERR1_1.fq.gz"
    stable = "ERR1_2.fq.gz"
    extra = "ERR1.fq.gz"
    signed = "ERR2.fq.gz"
    expired = f"/temporary/{signed}?signature=expired"
    renewed = f"/temporary/{signed}?signature=renewed"
    bytes_by_member = {member: member.encode("ascii") for member in (moving, stable, extra, signed)}
    old_urls = [f"/old/{moving}", f"/good/{stable}", f"/good/{extra}"]
    remapped_urls = [f"/good/{extra}", f"/moved/{moving}", f"/good/{stable}"]
    issued = Counter()
    after_lock = False

    def ena_row(run, locations):
        members = [path.rsplit("/", 1)[-1].split("?", 1)[0] for path in locations]
        payloads = [bytes_by_member.get(member, b"new run data") for member in members]
        return {
            "run_accession": run,
            "experiment_accession": "ERX1",
            "fastq_ftp": ";".join(archive.base + loc for loc in locations),
            "fastq_bytes": ";".join(str(len(data)) for data in payloads),
            "fastq_md5": ";".join(hashlib.md5(data, usedforsecurity=False).hexdigest() for data in payloads),
        }

    def metadata(request):
        assert request.url.host == "www.ebi.ac.uk" and request.url.params["result"] == "read_run"
        accession = request.url.params["accession"]
        issued[accession] += 1
        if accession == "ERP1":
            rows = [ena_row("ERR1", old_urls), ena_row("ERR2", [f"/temporary/{signed}?signature=registration"])]
            if after_lock:
                rows.append(ena_row("ERR3", ["/new/ERR3.fq.gz"]))
        elif accession == "ERR1":
            rows = [ena_row("ERR1", remapped_urls)]
        elif accession == "ERR2":
            rows = [ena_row("ERR2", [expired if issued[accession] == 1 else renewed])]
        else:
            pytest.fail(f"Unexpected archive metadata lookup for {accession}")
        return httpx.Response(200, json=rows)

    monkeypatch.setattr(cli, "MetadataClient", lambda **options: MetadataClient(
        transport=httpx.MockTransport(metadata), **options
    ))
    archive.routes[f"/good/{extra}"] = Response(bytes_by_member[extra])
    archive.routes[f"/good/{stable}"] = Response(bytes_by_member[stable])
    archive.routes[f"/moved/{moving}"] = Response(bytes_by_member[moving])
    archive.routes[expired] = Response(status=403)
    archive.routes[renewed] = Response(bytes_by_member[signed])
    archive.routes["/new/ERR3.fq.gz"] = Response(b"new run data")

    assert cli.main(["init"]) == 0
    assert cli.main(["add", "reads", "ERP1", "--name", "rnaseq"]) == 0
    assert archive.requests() == {}
    lock = tmp_path / "mona.lock"
    pinned = _state(lock)
    assert b"signature=" not in pinned[2]

    after_lock = True
    assert cli.main(["install"]) == 0
    assert issued == Counter({"ERP1": 1, "ERR1": 1, "ERR2": 2})
    first_requests = archive.requests()
    assert set(first_requests) == {("GET", path) for path in (*old_urls, f"/moved/{moving}", expired, renewed)}
    for path in (*old_urls[1:], f"/moved/{moving}", renewed):
        assert first_requests[("GET", path)] == 1
    assert _state(lock) == pinned
    files = _lock(tmp_path)["rnaseq"]["files"]
    assert {file["path"] for file in files} == {
        f"data/rnaseq/{run}/{member}"
        for run, members in (("ERR1", (moving, stable, extra)), ("ERR2", (signed,)))
        for member in members
    }
    for file in files:
        assert (tmp_path / file["path"]).read_bytes() == bytes_by_member[file["member"]]
    assert not (tmp_path / "data/rnaseq/ERR3").exists()
    assert cli.main(["install"]) == 0
    assert archive.requests() == first_requests and _state(lock) == pinned
    output = capsys.readouterr()
    assert "signature=" not in output.out + output.err
