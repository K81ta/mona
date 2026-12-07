import hashlib
import json
import threading
import tomllib
from importlib.metadata import version
from pathlib import Path

import pytest

from mona import cli

MANIFEST = Path("mona.toml")
LOCK = Path("mona.lock")
URL = "https://example.org/input.txt"


@pytest.fixture(autouse=True)
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return tmp_path


def manifest():
    document = tomllib.loads(MANIFEST.read_text())
    assert document["version"] == 6
    return document["input"]


def lock_records():
    document = json.loads(LOCK.read_bytes())
    assert document["lock_version"] == 6
    return document["files"]


def digest(data):
    return hashlib.sha256(data).hexdigest()


def source_url(url=URL):
    return {"kind": "url", "url": url}


def forbidden(*args, **kwargs):
    pytest.fail("the command attempted an operation outside its scope")


def test_init_creates_only_empty_manifest_in_current_directory(project, monkeypatch, capsys):
    assert cli.main(["init"]) == 0
    assert MANIFEST.read_bytes() == b"version = 6\ninput = []\n"
    assert not LOCK.exists()
    MANIFEST.write_text("version = 6\ninput = [] # notes\n")
    assert cli.main(["init"]) == 0
    assert "already exists" in capsys.readouterr().err
    assert MANIFEST.read_text() == "version = 6\ninput = [] # notes\n"
    nested = project / "nested"
    nested.mkdir()
    monkeypatch.chdir(nested)
    assert cli.main(["init"]) == 0
    assert manifest() == []
    assert (project / MANIFEST).read_text() == "version = 6\ninput = [] # notes\n"


def test_add_local_bootstraps_project_before_files_exist_then_reuses_input(project, monkeypatch, capsys):
    monkeypatch.setattr(cli, "MetadataClient", forbidden)
    monkeypatch.setattr(cli.fetcher, "measure", forbidden)
    args = ["add", "local", "fastq/reads.fastq.gz", "metadata.tsv"]
    assert cli.main(args) == 0
    assert capsys.readouterr().out == "out\nfastq/reads.fastq.gz\nmetadata.tsv\n"
    assert manifest() == [{"out": out, "source": {"kind": "local"}} for out in args[2:]]
    nested = project / "nested"
    nested.mkdir()
    original = MANIFEST.stat()
    monkeypatch.chdir(nested)
    assert cli.main(args) == 0
    assert capsys.readouterr().out == "out\nfastq/reads.fastq.gz\nmetadata.tsv\n"
    assert (project / MANIFEST).stat().st_ino == original.st_ino
    assert (project / MANIFEST).stat().st_mtime_ns == original.st_mtime_ns
    assert not (project / LOCK).exists()
    assert not list(nested.iterdir())


@pytest.mark.parametrize("initial", [
    'input = [] # list notes\n',
    'input = [\n  # list notes\n]\n',
    'input = [{out = "sample", source = {kind = "local"}}] # list notes\n',
    '[[input]] # list notes\nout = "sample"\nsource = {kind = "local"}\n',
])
def test_add_preserves_handwritten_manifest_comments(initial):
    MANIFEST.write_text("version = 6 # schema notes\n" + initial)
    assert cli.main(["add", "local", "new"]) == 0
    assert manifest()[-1] == {"out": "new", "source": {"kind": "local"}}
    assert "version = 6 # schema notes" in MANIFEST.read_text()
    assert "# list notes" in MANIFEST.read_text()


@pytest.mark.parametrize("initial", [
    'input = [{out = "sample", source = {kind = "url", url = "https://example.org/input.txt"}}] # notes\n',
    '[[input]]\nout = "sample"\nsource = {kind = "url", url = "https://example.org/input.txt"} # notes\n',
    '[[input]]\nout = "sample"\n[input.source]\nkind = "url" # notes\nurl = "https://example.org/input.txt"\n',
])
def test_add_replace_previews_both_edits_and_preserves_comments(initial, monkeypatch, capsys):
    before = "version = 6\n" + initial
    MANIFEST.write_text(before)
    Path("sample").write_bytes(b"unchanged")
    LOCK.write_bytes(b"never read")
    monkeypatch.setattr(cli, "MetadataClient", forbidden)
    monkeypatch.setattr(cli.fetcher, "measure", forbidden)
    monkeypatch.setattr(cli.fetcher, "fetch", forbidden)
    selection = ["local", "sample", "other"]
    assert cli.main(["add", "--dry-run", *selection]) == 2
    assert "sample: an input already declares a different source" in capsys.readouterr().err
    assert cli.main(["add", "--dry-run", "--replace", *selection]) == 0
    assert capsys.readouterr().out == (
        "out\taction\tchanges\nother\tadd\t\n"
        f"sample\treplace\tkind: 'url' -> 'local', url: '{URL}' -> (not declared)\n"
    )
    assert MANIFEST.read_text() == before
    assert cli.main(["add", "--replace", *selection]) == 0
    assert "# notes" in MANIFEST.read_text()
    assert manifest() == [{"out": out, "source": {"kind": "local"}} for out in ("sample", "other")]
    assert LOCK.read_bytes() == b"never read"
    assert Path("sample").read_bytes() == b"unchanged"
    assert not Path("other").exists()


def test_add_replace_emits_canonical_zenodo_fields_and_preserves_annotated_values(monkeypatch):
    MANIFEST.write_text('''version = 6
[[input]]
out = "sample"
[input.source] # source notes
member = "data.txt" # member notes
kind = "reads" # kind notes
archive = "ena"
run = "SRR1"
distribution = "submitted"
''')
    source = {"kind": "zenodo", "record": "1256592", "member": "data.txt"}
    monkeypatch.setattr(cli.providers.ProviderClient, "resolve", lambda *args: {"files": [source]})
    assert cli.main(["add", "--replace", "zenodo", "1256592", "--out", "sample"]) == 0
    assert manifest() == [{"out": "sample", "source": source}]
    assert MANIFEST.read_text().split("[input.source]", 1)[1] == (
        ' # source notes\nkind = "zenodo" # kind notes\nrecord = "1256592"\nmember = "data.txt" # member notes\n'
    )


def test_add_dry_run_uses_the_overridden_root_without_bootstrapping_it(project, monkeypatch, capsys):
    assert cli.main(["init"]) == 0
    root = project / "other"
    root.mkdir()
    Path("data").write_bytes(b"not a directory in the enclosing project")
    monkeypatch.setattr(cli, "MetadataClient", forbidden)
    monkeypatch.setattr(cli.fetcher, "measure", forbidden)
    monkeypatch.setattr(cli.fetcher, "fetch", forbidden)
    override = ["--project", str(root), "add"]
    selection = ["local", "data/sample"]
    capsys.readouterr()
    assert cli.main([*override, "--dry-run", *selection]) == 0
    assert capsys.readouterr().out == "out\taction\tchanges\ndata/sample\tadd\t\n"
    assert not list(root.iterdir())
    assert manifest() == []
    assert cli.main([*override, *selection]) == 0
    assert tomllib.loads((root / MANIFEST).read_text())["input"] == [
        {"out": "data/sample", "source": {"kind": "local"}},
    ]
    assert not (root / "data").exists()
    assert manifest() == []


@pytest.mark.parametrize("args", [[], ["--dry-run"], ["--replace"], ["--dry-run", "--replace"]])
def test_add_rejects_existing_file_directory_collisions_in_any_mode(args, capsys):
    Path("directory").mkdir()
    Path("file").touch()
    for out in ("directory", "file/nested"):
        assert cli.main(["add", *args, "local", "valid", out]) == 2
        assert out in capsys.readouterr().err
        assert not MANIFEST.exists()
        assert not Path("valid").exists()


def test_add_validates_the_whole_batch_and_does_not_read_lock(monkeypatch, capsys):
    monkeypatch.setattr(cli, "MetadataClient", forbidden)
    LOCK.write_bytes(b"unreadable lock syntax")
    assert cli.main(["add", "url", URL, "--out", "subset/file"]) == 0
    assert cli.main(["add", "url", URL, "--out", "second"]) == 0
    original = MANIFEST.read_bytes()
    for outputs in (["ok", "subset"], ["ok", "subset/file"], ["ok", "ok"], ["ok", "../bad"]):
        assert cli.main(["add", "local", *outputs]) == 2
        assert MANIFEST.read_bytes() == original
    assert manifest() == [{"out": out, "source": source_url()} for out in ("subset/file", "second")]
    assert LOCK.read_bytes() == b"unreadable lock syntax"
    error = capsys.readouterr().err
    assert "subset/file" in error and "different source" in error and "duplicate destination" in error


def test_add_manifest_schema_error_stops_before_metadata(monkeypatch, capsys):
    before = b'version = 6\n[[input]]\nout = "a"\nsource = {kind = "local", checksum = "unknown"}\n'
    MANIFEST.write_bytes(before)
    monkeypatch.setattr(cli, "MetadataClient", forbidden)
    assert cli.main(["add", "reads", "SRR1039508"]) == 2
    assert "unknown keys: checksum" in capsys.readouterr().err
    assert MANIFEST.read_bytes() == before
    assert not LOCK.exists()


def test_add_url_rejects_ncbi_redirect_paths_without_echoing_them(capsys):
    url = "https://locate.ncbi.nlm.nih.gov/sdlr/temporary-credential"
    assert cli.main(["add", "url", url]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "shareable" in captured.err
    assert "temporary-credential" not in captured.err
    assert not MANIFEST.exists()


def test_add_reads_expands_archive_metadata_with_optional_placement(monkeypatch, capsys):
    calls = []

    def resolve(self, category, name, spec):
        calls.append((category, name, spec))
        return {"files": [{"kind": "reads", "archive": "ena", "run": "SRR1039508", "distribution": "ena_fastq",
                           "member": f"SRR1039508_{mate}.fastq.gz"} for mate in (2, 1)]}

    monkeypatch.setattr(cli.providers.ProviderClient, "resolve", resolve)
    monkeypatch.setattr(cli.fetcher, "fetch", forbidden)
    args = ["reads", "SRR1039508", "--out-dir", "reads"]
    assert cli.main(["add", "--dry-run", *args]) == 0
    assert not MANIFEST.exists()
    assert not Path("reads").exists()
    preview = capsys.readouterr().out
    assert cli.main(["add", *args]) == 0
    assert calls == [("reads", "SRR1039508", {"accession": "SRR1039508", "distribution": "ena_fastq"})] * 2
    entries = manifest()
    assert len(entries) == 2
    for mate, entry in enumerate(entries, 1):
        member = f"SRR1039508_{mate}.fastq.gz"
        assert f"reads/SRR1039508/{member}\tadd\t\n" in preview
        assert entry == {
            "out": f"reads/SRR1039508/{member}",
            "source": {"kind": "reads", "archive": "ena", "run": "SRR1039508", "distribution": "ena_fastq", "member": member},
        }
    before = MANIFEST.read_bytes()
    assert cli.main(["add", "reads", "SRR1039508", "--out", "specific.fq.gz"]) == 2
    assert "--out requires one file" in capsys.readouterr().err
    assert MANIFEST.read_bytes() == before
    assert not LOCK.exists()


def test_add_reference_passes_filters_and_keeps_an_exact_member(monkeypatch):
    def resolve(self, category, name, spec):
        assert category == "reference" and name == "gencode"
        assert spec == {"provider": "gencode", "release": "46", "files": ["gencode.v46.annotation.gtf.gz"]}
        return {"files": [{"kind": "reference", "provider": "gencode", "release": "46",
                           "member": "gencode.v46.annotation.gtf.gz"}]}

    monkeypatch.setattr(cli.providers.ProviderClient, "resolve", resolve)
    assert cli.main(["add", "reference", "--provider", "gencode", "--release", "46", "--file",
                     "gencode.v46.annotation.gtf.gz", "--out", "refs/annotation.gtf.gz"]) == 0
    assert manifest() == [{"out": "refs/annotation.gtf.gz",
                           "source": {"kind": "reference", "provider": "gencode", "release": "46",
                                      "member": "gencode.v46.annotation.gtf.gz"}}]


def test_lock_is_deterministic_offline_and_retains_previous_lock_on_failure(monkeypatch, capsys):
    monkeypatch.setattr(cli, "MetadataClient", forbidden)
    monkeypatch.setattr(cli.fetcher, "fetch", forbidden)
    assert cli.main(["add", "url", URL, "--out", "z.txt"]) == 0
    assert cli.main(["add", "local", "a.txt"]) == 0
    Path("z.txt").write_bytes(b"file placed by hand")
    Path("a.txt").write_bytes(b"")
    LOCK.write_bytes(b"obsolete lock syntax")
    assert cli.main(["lock"]) == 0
    assert list(lock_records()) == ["a.txt", "z.txt"]
    assert lock_records()["a.txt"] == {"size_bytes": 0, "sha256": digest(b"")}
    assert lock_records()["z.txt"] == {"size_bytes": 19, "sha256": digest(b"file placed by hand")}
    assert capsys.readouterr().out.endswith(f"out\tsize_bytes\tsha256\na.txt\t0\t{digest(b'')}\nz.txt\t19\t{digest(b'file placed by hand')}\n")
    before = LOCK.read_bytes()
    header, *blocks = MANIFEST.read_text().split("[[input]]\n")
    MANIFEST.write_text(header + "".join("[[input]]\n" + block for block in reversed(blocks)))
    assert cli.main(["lock"]) == 0
    assert LOCK.read_bytes() == before
    Path("z.txt").unlink()
    assert cli.main(["lock"]) == 1
    assert "z.txt: missing input file" in capsys.readouterr().err
    assert LOCK.read_bytes() == before


def test_selective_lock_rejects_collisions_with_carried_records_before_measurement(monkeypatch, capsys):
    assert cli.main(["add", "local", "a"]) == 0
    Path("a").write_bytes(b"original")
    assert cli.main(["lock"]) == 0
    before = LOCK.read_bytes()
    MANIFEST.unlink()
    Path("a").unlink()
    assert cli.main(["add", "local", "a/nested"]) == 0
    Path("a").mkdir()
    Path("a/nested").write_bytes(b"new")
    measure = cli.fetcher.measure
    monkeypatch.setattr(cli.fetcher, "measure", forbidden)
    monkeypatch.setattr(cli.fetcher, "lock_fetch", forbidden)
    for flags in ([], ["--fetch"]):
        assert cli.main(["lock", *flags, "a/nested"]) == 2
        assert "destination path collision" in capsys.readouterr().err
        assert LOCK.read_bytes() == before
    assert cli.main(["lock", "--prune"]) == 0
    monkeypatch.setattr(cli.fetcher, "measure", measure)
    assert cli.main(["lock", "a/nested"]) == 0
    assert list(lock_records()) == ["a/nested"]


@pytest.mark.skipif(cli.os.name == "nt", reason="creating symlinks on Windows may require elevated privileges")
def test_selective_lock_preflights_a_symlink_alias_to_a_carried_record(monkeypatch, capsys):
    assert cli.main(["add", "local", "original"]) == 0
    Path("original").write_bytes(b"data")
    assert cli.main(["lock"]) == 0
    before = LOCK.read_bytes()
    MANIFEST.write_text('version = 6\ninput = [{out = "alias", source = {kind = "local"}}]\n')
    Path("alias").symlink_to("original")
    monkeypatch.setattr(cli.fetcher, "measure", forbidden)
    assert cli.main(["lock", "alias"]) == 2
    error = capsys.readouterr().err
    assert "duplicate destination path" in error and "original" in error and "alias" in error
    assert LOCK.read_bytes() == before
    assert cli.main(["lock", "--prune"]) == 0
    assert lock_records() == {}


def test_lock_prune_removes_all_undeclared_records_and_keeps_surviving_digests(monkeypatch, capsys):
    assert cli.main(["add", "local", "a", "b", "c"]) == 0
    for out in ("a", "b", "c"):
        Path(out).write_bytes(out.encode())
    assert cli.main(["lock"]) == 0
    original = lock_records()
    MANIFEST.write_text(
        'version = 6\ninput = [{out = "a", source = {kind = "url", url = "https://example.org/input.txt"}}]\n'
    )
    Path("a").unlink()
    monkeypatch.setattr(cli, "MetadataClient", forbidden)
    monkeypatch.setattr(cli.fetcher, "measure", forbidden)
    monkeypatch.setattr(cli.models, "project_path", forbidden)
    capsys.readouterr()
    assert cli.main(["lock", "--prune"]) == 0
    assert capsys.readouterr().out == "out\nb\nc\n"
    assert lock_records() == {"a": original["a"]}
    assert Path("b").read_bytes() == b"b"
    assert Path("c").read_bytes() == b"c"
    assert cli.main(["status", "a"]) == 0
    assert capsys.readouterr().out == "out\tstatus\na\tlocked\n"


@pytest.mark.parametrize("has_lock", [False, True])
def test_lock_prune_no_op_leaves_metadata_untouched(has_lock, monkeypatch, capsys):
    assert cli.main(["add", "local", "a"]) == 0
    if has_lock:
        Path("a").write_bytes(b"fixture")
        assert cli.main(["lock"]) == 0
        previous = b"   " + LOCK.read_bytes()
        LOCK.write_bytes(previous)
        original = LOCK.stat()
        Path("a").unlink()
    monkeypatch.setattr(cli, "_commit", forbidden)
    monkeypatch.setattr(cli, "MetadataClient", forbidden)
    monkeypatch.setattr(cli.fetcher, "measure", forbidden)
    capsys.readouterr()
    assert cli.main(["lock", "--prune"]) == 0
    assert capsys.readouterr().out == "out\n"
    if has_lock:
        assert LOCK.read_bytes() == previous
        assert (LOCK.stat().st_ino, LOCK.stat().st_mtime_ns) == (original.st_ino, original.st_mtime_ns)
    else:
        assert not LOCK.exists()


@pytest.mark.parametrize("command", ["lock", "restore"])
def test_explicit_measurement_or_restore_rejects_an_undeclared_path_before_reading_lock(command, monkeypatch, capsys):
    assert cli.main(["add", "local", "a", "b"]) == 0
    for out in ("a", "b"):
        Path(out).write_bytes(out.encode())
    assert cli.main(["lock"]) == 0
    previous = LOCK.read_bytes()
    MANIFEST.write_text('version = 6\ninput = [{out = "a", source = {kind = "local"}}]\n')
    snapshot = cli._snapshot

    def read_metadata(path):
        assert path.name == "mona.toml"
        return snapshot(path)

    monkeypatch.setattr(cli, "_snapshot", read_metadata)
    monkeypatch.setattr(cli, "_commit", forbidden)
    monkeypatch.setattr(cli.fetcher, "measure", forbidden)
    monkeypatch.setattr(cli.fetcher, "restore", forbidden)
    assert cli.main([command, "a", "b"]) == 2
    assert "unknown output path: 'b'" in capsys.readouterr().err
    assert LOCK.read_bytes() == previous
    assert Path("b").read_bytes() == b"b"


def test_status_check_distinguishes_a_missing_lock_from_an_empty_lock(monkeypatch, capsys):
    assert cli.main(["init"]) == 0
    monkeypatch.setattr(cli, "MetadataClient", forbidden)
    monkeypatch.setattr(cli.fetcher, "measure", forbidden)
    monkeypatch.setattr(cli.fetcher, "check", forbidden)
    assert cli.main(["status"]) == 0
    assert capsys.readouterr().out == "out\tstatus\n"
    assert cli.main(["status", "--check"]) == 1
    assert capsys.readouterr().out == "out\tstatus\n"
    assert not LOCK.exists()
    LOCK.write_text(cli.models.serialize_lock({}))
    assert cli.main(["status", "--check"]) == 0
    assert capsys.readouterr().out == "out\tstatus\n"


def test_fetch_checks_only_requested_outputs_without_reading_lock(monkeypatch, capsys):
    assert cli.main(["add", "local", "a", "b"]) == 0
    assert cli.main(["add", "url", URL, "--out", "c"]) == 0
    LOCK.write_bytes(b"malformed lock")
    before = MANIFEST.read_bytes()
    calls = []

    def fetch(root, entries, *, locate, jobs, retry):
        assert root == Path.cwd() and jobs == 2
        assert entries == {"b": {"kind": "local"}, "c": source_url()}
        calls.append(entries)
        return [{"out": "b", "status": "present"}, {"out": "c", "status": "fetched"}]

    monkeypatch.setattr(cli.fetcher, "fetch", fetch)
    monkeypatch.setattr(cli, "MetadataClient", forbidden)
    capsys.readouterr()
    assert cli.main(["fetch", "--jobs", "2", "c", "b", "b"]) == 0
    assert capsys.readouterr().out == "out\tstatus\nb\tpresent\nc\tfetched\n"
    assert cli.main(["fetch", "--jobs", "2", "b", "unknown"]) == 2
    assert "unknown" in capsys.readouterr().err
    assert len(calls) == 1
    assert MANIFEST.read_bytes() == before
    assert LOCK.read_bytes() == b"malformed lock"


def test_restore_preflights_full_scope_and_reports_all_unmatched_paths(monkeypatch, capsys):
    for out in ("A", "B"):
        assert cli.main(["add", "url", URL, "--out", out]) == 0
        Path(out).write_bytes(out.encode())
    assert cli.main(["lock"]) == 0
    old_lock = LOCK.read_bytes()
    MANIFEST.write_text('''version = 6
[[input]]
out = "A"
source = {kind = "url", url = "https://example.org/changed", checksum = "md5:00000000000000000000000000000000"}
[[input]]
out = "C"
source = {kind = "local"}
''')
    monkeypatch.setattr(cli.fetcher, "restore", forbidden)
    assert cli.main(["restore"]) == 1
    error = capsys.readouterr().err
    assert "A:" not in error
    assert "B: removed from mona.toml" in error
    assert "C: no locked digest" in error
    assert LOCK.read_bytes() == old_lock


@pytest.mark.parametrize("outputs", [[], ["file"]])
def test_restore_requires_a_lock_file(outputs, monkeypatch, capsys):
    assert cli.main(["add", "url", URL, "--out", "file"]) == 0
    monkeypatch.setattr(cli, "MetadataClient", forbidden)
    monkeypatch.setattr(cli.fetcher, "restore", forbidden)
    assert cli.main(["restore", *outputs]) == 2
    assert "missing mona.lock" in capsys.readouterr().err


def test_check_is_offline_in_a_lock_only_project(project, monkeypatch, capsys):
    assert cli.main(["add", "local", "good", "bad", "gone", "directory"]) == 0
    for out in ("good", "bad", "gone", "directory"):
        Path(out).write_bytes(b"before")
    assert cli.main(["lock"]) == 0
    lock_bytes = LOCK.read_bytes()
    MANIFEST.unlink()
    Path("bad").write_bytes(b"after")
    Path("gone").unlink()
    Path("directory").unlink()
    Path("directory").mkdir()
    nested = Path("nested")
    nested.mkdir()
    monkeypatch.chdir(nested)
    monkeypatch.setattr(cli, "_commit", forbidden)
    monkeypatch.setattr(cli, "MetadataClient", forbidden)
    monkeypatch.setattr(cli.models, "loads_manifest", forbidden)
    snapshot = cli._snapshot

    def read(path):
        assert path == project / LOCK
        return snapshot(path)

    monkeypatch.setattr(cli, "_snapshot", read)
    capsys.readouterr()
    assert cli.main(["check"]) == 1
    statuses = (("bad", "mismatch"), ("directory", "unreadable"), ("gone", "missing"), ("good", "ok"))
    assert capsys.readouterr().out == "out\tstatus\tsha256\n" + "".join(
        f"{out}\t{status}\t{digest(b'before')}\n" for out, status in statuses
    )
    measure = cli.fetcher._measure_final
    calls = []

    def measured(root, final, **kwargs):
        assert final == project / "good"
        calls.append(final)
        return measure(root, final, **kwargs)

    monkeypatch.setattr(cli.fetcher, "_measure_final", measured)
    assert cli.main(["check", "good", "good"]) == 0
    assert calls == [project / "good"]
    assert capsys.readouterr().out == f"out\tstatus\tsha256\ngood\tok\t{digest(b'before')}\n"
    assert (project / LOCK).read_bytes() == lock_bytes
    assert not (project / MANIFEST).exists()


def test_check_does_not_use_parent_lock_for_nested_project(monkeypatch, capsys):
    assert cli.main(["init"]) == 0
    assert cli.main(["lock"]) == 0
    nested = Path("nested")
    nested.mkdir()
    monkeypatch.chdir(nested)
    MANIFEST.write_bytes(b"intentionally malformed and unread by check")
    monkeypatch.setattr(cli.fetcher, "check", forbidden)
    assert cli.main(["check"]) == 2
    assert "missing mona.lock" in capsys.readouterr().err


@pytest.mark.parametrize(("lock_version", "record", "message"), [
    (5, {"source": {"kind": "local"}, "size_bytes": 0, "sha256": digest(b"")}, "format 5 is unsupported"),
    (6, {"source": {"kind": "local"}, "size_bytes": 0, "sha256": digest(b"")}, "unknown keys: source"),
    (6, {"size_bytes": 0, "sha256": "bad"}, "64 hex digits"),
])
def test_invalid_lock_fails_before_transfer_or_file_check(lock_version, record, message, monkeypatch, capsys):
    assert cli.main(["add", "local", "file"]) == 0
    original = json.dumps({"lock_version": lock_version, "files": {"file": record}}).encode()
    LOCK.write_bytes(original)
    with monkeypatch.context() as patch:
        for method in ("restore", "check", "measure", "lock_fetch"):
            patch.setattr(cli.fetcher, method, forbidden)
        for command in (["restore"], ["check"], ["status"], ["lock", "file"], ["lock", "--prune"],
                        ["lock", "--fetch", "file"]):
            assert cli.main(command) == 2
            error = capsys.readouterr().err
            assert "mona.lock" in error and message in error
            assert LOCK.read_bytes() == original

    if lock_version == 5:
        Path("file").write_bytes(b"file")
        assert cli.main(["lock"]) == 0
        assert lock_records() == {"file": {"size_bytes": 4, "sha256": digest(b"file")}}


@pytest.mark.parametrize("flags", [[], ["--dry-run"]])
def test_external_edit_while_expanding_is_preserved(flags, monkeypatch, capsys):
    assert cli.main(["init"]) == 0
    edited = MANIFEST.read_bytes() + b"# edit in another process\n"
    expand = cli.planner.expand

    def edit(*args, **kwargs):
        MANIFEST.write_bytes(edited)
        return expand(*args, **kwargs)

    monkeypatch.setattr(cli.planner, "expand", edit)
    assert cli.main(["add", *flags, "local", "file"]) == 1
    assert "project files changed" in capsys.readouterr().err
    assert MANIFEST.read_bytes() == edited
    assert list(Path.cwd().iterdir()) == [Path.cwd() / MANIFEST]


def test_failed_lock_replacement_retains_previous_records(monkeypatch, capsys):
    assert cli.main(["add", "local", "file"]) == 0
    Path("file").write_bytes(b"original")
    assert cli.main(["lock"]) == 0
    before = LOCK.read_bytes()
    Path("file").write_bytes(b"new bytes")

    def fail(staged, final):
        assert final.name == "mona.lock"
        raise OSError("disk error")

    monkeypatch.setattr(cli.os, "replace", fail)
    assert cli.main(["lock"]) == 1
    assert "disk error" in capsys.readouterr().err
    assert LOCK.read_bytes() == before
    assert sorted(path.name for path in Path.cwd().iterdir()) == ["file", "mona.lock", "mona.toml"]


@pytest.mark.skipif(cli.os.name == "nt", reason="advisory directory lock is Unix-only")
def test_concurrent_additions_are_retained():
    statuses = []
    start = threading.Barrier(2)

    def declare(name):
        start.wait(timeout=10)
        statuses.append(cli.main(["add", "local", name]))

    workers = [threading.Thread(target=declare, args=(name,)) for name in ("a", "b")]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(10)
    assert statuses == [0, 0]
    assert {entry["out"] for entry in manifest()} == {"a", "b"}
    assert not LOCK.exists()


@pytest.mark.parametrize("flag", ["-V", "--version"])
def test_version_reports_installed_distribution(flag, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main([flag])
    assert exc.value.code == 0
    assert capsys.readouterr() == (f"mona {version('mona-biodata')}\n", "")


@pytest.mark.parametrize("command", [
    ["fetch", "--jobs"], ["restore", "--jobs"], ["lock", "--fetch", "--jobs"], ["search", "reference", "--taxon"],
])
@pytest.mark.parametrize("value", ["abc", "1.5", "0", "-1"])
def test_invalid_positive_integer(command, value, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main([*command, value])
    assert exc.value.code == 2
    assert f"argument {command[-1]}: expected a positive integer" in capsys.readouterr().err


@pytest.mark.parametrize("args", [
    ["search", "url"],
    ["add", "local"],
    ["add", "local", "file", "--out", "elsewhere"],
    ["add", "url", URL, "--out", "a", "--out-dir", "b"],
    ["check", "--jobs", "2"],
    ["lock", "--prune", "file"],
    ["lock", "file", "--prune"],
    ["lock", "--fetch", "--prune"],
    ["lock", "--jobs", "2"],
    ["fetch", "--lock"],
    ["restore", "--from-source"],
])
def test_invalid_usage(args):
    with pytest.raises(SystemExit) as exc:
        cli.main(args)
    assert exc.value.code == 2


def test_interrupted_search_returns_130(monkeypatch):
    def interrupt(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli.providers.ProviderClient, "search_reference", interrupt)
    assert cli.main(["search", "reference"]) == 130


def test_interrupted_lock_fetch_returns_130_and_preserves_lock(monkeypatch):
    assert cli.main(["add", "local", "file"]) == 0
    Path("file").write_bytes(b"file")
    assert cli.main(["lock"]) == 0
    original = LOCK.read_bytes()

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli.fetcher, "lock_fetch", interrupt)
    assert cli.main(["lock", "--fetch"]) == 130
    assert LOCK.read_bytes() == original
