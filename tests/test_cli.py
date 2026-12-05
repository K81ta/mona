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
    assert document["version"] == 4
    return document["input"]


def lock_records():
    document = json.loads(LOCK.read_bytes())
    assert document["lock_version"] == 4
    return document["files"]


def digest(data):
    return hashlib.sha256(data).hexdigest()


def source_url(url=URL):
    return {"kind": "url", "url": url}


def forbidden(*args, **kwargs):
    pytest.fail("the command attempted an operation outside its scope")


def test_init_creates_only_empty_manifest_in_current_directory(project, monkeypatch, capsys):
    assert cli.main(["init"]) == 0
    assert MANIFEST.read_bytes() == b"version = 4\ninput = []\n"
    assert not LOCK.exists()
    MANIFEST.write_text("version = 4\ninput = [] # notes\n")
    assert cli.main(["init"]) == 0
    assert "already exists" in capsys.readouterr().err
    assert MANIFEST.read_text() == "version = 4\ninput = [] # notes\n"
    nested = project / "nested"
    nested.mkdir()
    monkeypatch.chdir(nested)
    assert cli.main(["init"]) == 0
    assert manifest() == []
    assert (project / MANIFEST).read_text() == "version = 4\ninput = [] # notes\n"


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
    MANIFEST.write_text("version = 4 # schema notes\n" + initial)
    assert cli.main(["add", "local", "new"]) == 0
    assert manifest()[-1] == {"out": "new", "source": {"kind": "local"}}
    assert "version = 4 # schema notes" in MANIFEST.read_text()
    assert "# list notes" in MANIFEST.read_text()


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
    before = b'version = 4\n[[input]]\nout = "a"\nsource = {kind = "local", checksum = "unknown"}\n'
    MANIFEST.write_bytes(before)
    monkeypatch.setattr(cli, "MetadataClient", forbidden)
    assert cli.main(["add", "reads", "SRR1039508"]) == 2
    assert "unknown keys: checksum" in capsys.readouterr().err
    assert MANIFEST.read_bytes() == before
    assert not LOCK.exists()


def test_add_reads_expands_archive_metadata_with_optional_placement(monkeypatch, capsys):
    calls = []

    def resolve(self, category, name, spec):
        calls.append((category, name, spec))
        return {"files": [{"archive": "ena", "run": "SRR1039508", "member": f"SRR1039508_{mate}.fastq.gz"}
                          for mate in (2, 1)]}

    monkeypatch.setattr(cli.providers.ProviderClient, "resolve", resolve)
    monkeypatch.setattr(cli.fetcher, "install", forbidden)
    assert cli.main(["add", "reads", "SRR1039508", "--out-dir", "reads"]) == 0
    assert calls == [("reads", "SRR1039508", {"accession": "SRR1039508", "format": "ena_fastq"})]
    entries = manifest()
    assert len(entries) == 2
    for mate, entry in enumerate(entries, 1):
        member = f"SRR1039508_{mate}.fastq.gz"
        assert entry == {
            "out": f"reads/SRR1039508/{member}",
            "source": {"kind": "reads", "archive": "ena", "run": "SRR1039508", "format": "ena_fastq", "member": member},
        }
    before = MANIFEST.read_bytes()
    assert cli.main(["add", "reads", "SRR1039508", "--out", "specific.fq.gz"]) == 2
    assert "--out requires one file" in capsys.readouterr().err
    assert MANIFEST.read_bytes() == before
    assert not LOCK.exists()


def test_add_reference_passes_filters_and_keeps_an_exact_member(monkeypatch):
    def resolve(self, category, name, spec):
        assert category == "reference" and name == "human"
        assert spec == {"provider": "ensembl", "species": "homo_sapiens", "release": "115", "files": ["*.gtf.gz"]}
        return {"resolved": {"provider": "ensembl", "release": "115", "distribution": "release-115"},
                "files": [{"member": "homo_sapiens/sample.gtf.gz"}]}

    monkeypatch.setattr(cli.providers.ProviderClient, "resolve", resolve)
    assert cli.main(["add", "reference", "--provider", "ensembl", "--name", "human", "--species", "homo_sapiens",
                     "--release", "115", "--file", "*.gtf.gz"]) == 0
    assert manifest() == [{"out": "data/human/homo_sapiens/sample.gtf.gz",
                           "source": {"kind": "reference", "provider": "ensembl", "release": "115",
                                      "distribution": "release-115", "member": "homo_sapiens/sample.gtf.gz"}}]


def test_lock_is_deterministic_offline_and_retains_previous_lock_on_failure(monkeypatch, capsys):
    monkeypatch.setattr(cli, "MetadataClient", forbidden)
    monkeypatch.setattr(cli.fetcher, "install", forbidden)
    assert cli.main(["add", "url", URL, "--out", "z.txt"]) == 0
    assert cli.main(["add", "local", "a.txt"]) == 0
    Path("z.txt").write_bytes(b"file placed by hand")
    Path("a.txt").write_bytes(b"")
    LOCK.write_bytes(b"obsolete lock syntax")
    assert cli.main(["lock"]) == 0
    assert list(lock_records()) == ["a.txt", "z.txt"]
    assert lock_records()["a.txt"] == {"source": {"kind": "local"}, "size_bytes": 0, "sha256": digest(b"")}
    assert lock_records()["z.txt"] == {"source": source_url(), "size_bytes": 19, "sha256": digest(b"file placed by hand")}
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


def test_install_only_uses_matching_records_and_reports_unlocked(monkeypatch, capsys):
    assert cli.main(["add", "local", "A"]) == 0
    Path("A").write_bytes(b"first")
    assert cli.main(["lock"]) == 0
    assert cli.main(["add", "url", URL, "--out", "B"]) == 0
    before = {path: path.read_bytes() for path in (MANIFEST, LOCK)}
    capsys.readouterr()

    def install(root, entries, locked, *, locate, verify_source, jobs):
        assert root == Path.cwd()
        assert entries == {"A": {"kind": "local"}, "B": source_url()}
        assert locked == lock_records()
        assert locate(entries["B"]) == URL
        assert not verify_source and jobs == 2

    monkeypatch.setattr(cli.fetcher, "install", install)
    monkeypatch.setattr(cli, "MetadataClient", forbidden)
    assert cli.main(["install", "--jobs", "2", "--only", "A", "--only", "B"]) == 0
    assert "B: no locked digest" in capsys.readouterr().err
    assert {path: path.read_bytes() for path in (MANIFEST, LOCK)} == before


def test_stale_install_preflights_globally_and_reports_all_changed_fields(monkeypatch, capsys):
    for out in ("A", "B"):
        assert cli.main(["add", "url", URL, "--out", out]) == 0
        Path(out).write_bytes(out.encode())
    assert cli.main(["lock"]) == 0
    old_lock = LOCK.read_bytes()
    MANIFEST.write_text('''version = 4
[[input]]
out = "A"
source = {kind = "url", url = "https://example.org/changed", checksum = "md5:00000000000000000000000000000000"}
[[input]]
out = "C"
source = {kind = "local"}
''')
    monkeypatch.setattr(cli.fetcher, "install", forbidden)
    assert cli.main(["install", "--only", "C"]) == 1
    error = capsys.readouterr().err
    assert "A: locked source differs" in error
    assert "checksum:" in error
    assert f"url: '{URL}' -> 'https://example.org/changed'" in error
    assert "B: removed from mona.toml" in error
    assert LOCK.read_bytes() == old_lock


def test_from_manifest_reconciles_only_explicit_output_without_reading_lock(monkeypatch, capsys):
    assert cli.main(["add", "local", "a", "b"]) == 0
    LOCK.write_bytes(b"malformed lock")

    def install(root, entries, locked, *, locate, verify_source, jobs):
        assert entries == {"b": {"kind": "local"}}
        assert locked == {}
        assert not verify_source

    monkeypatch.setattr(cli.fetcher, "install", install)
    assert cli.main(["install", "--from-manifest", "b"]) == 0
    assert "b: using mona.toml without consulting mona.lock" in capsys.readouterr().err
    assert LOCK.read_bytes() == b"malformed lock"
    assert cli.main(["install", "--from-manifest", "unknown"]) == 2
    assert "unknown" in capsys.readouterr().err


def test_source_verification_requires_local_stale_and_unlocked_preflight(monkeypatch, capsys):
    assert cli.main(["add", "local", "local"]) == 0
    for out in ("fresh", "stale"):
        assert cli.main(["add", "url", URL, "--out", out]) == 0
    for out in ("local", "fresh", "stale"):
        Path(out).write_bytes(b"placed")
    assert cli.main(["lock"]) == 0
    MANIFEST.write_text(MANIFEST.read_text().replace(
        f'out = "stale"\nsource = {{kind = "url", url = "{URL}"}}',
        'out = "stale"\nsource = {kind = "url", url = "https://example.org/stale"}',
    ))
    assert cli.main(["add", "url", URL, "--out", "unlocked"]) == 0
    with monkeypatch.context() as patch:
        patch.setattr(cli.fetcher, "install", forbidden)
        assert cli.main(["install", "--verify-source"]) == 1
    error = capsys.readouterr().err
    assert "local: local input has no remote source" in error
    assert "stale: locked source differs" in error
    assert "unlocked: no locked digest" in error

    def install(root, entries, locked, *, locate, jobs, verify_source):
        assert verify_source
        assert entries == {"fresh": source_url()}
        assert locked == {"fresh": lock_records()["fresh"]}

    monkeypatch.setattr(cli.fetcher, "install", install)
    assert cli.main(["install", "--verify-source", "--only", "fresh"]) == 0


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
    measure = cli.fetcher.measure

    def measured(root, out):
        assert out == "good"
        return measure(root, out)

    monkeypatch.setattr(cli.fetcher, "measure", measured)
    assert cli.main(["check", "--only", "good"]) == 0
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


def test_invalid_lock_fails_before_transfer_or_file_check(monkeypatch, capsys):
    assert cli.main(["add", "local", "file"]) == 0
    LOCK.write_text(json.dumps({
        "lock_version": 4,
        "files": {"file": {"source": {"kind": "local"}, "size_bytes": 0, "sha256": "bad"}},
    }))
    monkeypatch.setattr(cli.fetcher, "install", forbidden)
    monkeypatch.setattr(cli.fetcher, "check", forbidden)
    for command in (["install"], ["check"]):
        assert cli.main(command) == 2
        assert "mona.lock" in capsys.readouterr().err


def test_external_edit_while_expanding_is_preserved(monkeypatch, capsys):
    assert cli.main(["init"]) == 0
    edited = MANIFEST.read_bytes() + b"# edit in another process\n"
    expand = cli.planner.expand

    def edit(*args, **kwargs):
        MANIFEST.write_bytes(edited)
        return expand(*args, **kwargs)

    monkeypatch.setattr(cli.planner, "expand", edit)
    assert cli.main(["add", "local", "file"]) == 1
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


@pytest.mark.parametrize("command", [["install", "--jobs"], ["search", "reference", "--taxon"]])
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
    ["install", "--from-manifest", "a", "--verify-source"],
    ["install", "--from-manifest", "a", "--only", "a"],
    ["install", "--from-manifest", "a", "--from-manifest", "b"],
    ["install", "--from-manifest"],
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
