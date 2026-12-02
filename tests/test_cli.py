import hashlib
from importlib.metadata import version
import json
from pathlib import Path
import threading
import tomllib

import pytest

from mona import cli
from mona.models import DataError, SpecError, read_lock


MD5 = "md5:" + "5a" * 16
SUMMARY_HEADER = "name\truns\tfiles\tknown_bytes\tunknown_size_files\tunpinned_files\tdestination"


@pytest.fixture(autouse=True)
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MONA_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(cli.direct, "resolve_url", lambda *args: {"files": [{}]})
    return tmp_path


@pytest.fixture
def catalog(monkeypatch):
    calls = []

    class Metadata:
        def __init__(self, refresh=False):
            self.refresh = refresh
            calls.append(("metadata", self.refresh))

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

    class Provider:
        def __init__(self, metadata):
            self.metadata = metadata

        def resolve(self, category, name, spec):
            calls.append(("resolve", self.metadata.refresh, category, name, spec))
            if spec.get("accession") == "ERR404":
                raise SpecError("run ERR404 does not have the selected format")
            if category == "reference":
                return {"resolved": {"provider": "ncbi_refseq", "assembly": "GCF_002263795.3"},
                        "files": [{"member": "genome.fa.gz", "checksum": MD5,
                                   "url": "https://example.org/genome.fa.gz"}]}
            return {"files": [
                {"member": "first.fq.gz", "archive": "ena", "run": "ERR11",
                 "url": "https://example.org/first.fq.gz", "size_bytes": 0, "checksum": MD5},
                {"member": "second.fq.gz", "archive": "ena", "run": "ERR11",
                 "url": "https://example.org/second.fq.gz", "size_bytes": 10, "checksum": MD5},
                {"member": "unpaired.fq.gz", "archive": "ena", "run": "ERR12",
                 "url": "https://example.org/unpaired.fq.gz"},
            ]}

        def search_reference(self, spec, query=None):
            calls.append(("reference", spec, query))
            return [{"provider": "ensembl", "species": "homo_sapiens", "taxon": 9606, "assembly": "GRCh38",
                     "release": "116", "annotation": "116", "format": "fasta", "file": "dna/control.fa.gz"}]

        def search_reads(self, accession, format):
            calls.append(("reads", accession, format))
            return ([{"accession": accession, "run": "ERR11", "experiment": "ERX11", "sample": "SAMEA1",
                      "geo_sample": "GSM42", "archive": "ena", "format": format, "file": "read.fq.gz",
                      "size_bytes": 0, "checksum": MD5, "status": "available"},
                     {"accession": accession, "run": "ERR12", "format": format, "status": "unavailable"}],
                    ["ERR12: format unavailable"], True)

        def locate(self, resolved, spec, file):
            calls.append(("locate", resolved, spec, file))
            return "https://example.org/new-location"

    monkeypatch.setattr(cli, "MetadataClient", Metadata)
    monkeypatch.setattr(cli.providers, "ProviderClient", Provider)
    return calls


def add_reads(name, accession="ERR11", *args):
    return cli.main(["add", "reads", accession, "--name", name, *args])


def add_url(name, *args):
    return cli.main(["add", "url", f"https://example.org/{name}.txt", "--name", name, *args])


def content():
    return {name: Path(name).read_bytes() for name in ("mona.toml", "mona.lock")}


def digest(value):
    return "sha256:" + hashlib.sha256(value).hexdigest()


def test_init_preserves_existing_manifest_and_never_walks_up(project, monkeypatch, capsys):
    assert add_url("missing") == 2
    assert cli.main(["lock"]) == 2
    assert cli.main(["install", "--check"]) == 2
    assert capsys.readouterr().err.count("run mona init") == 3
    assert cli.main(["init"]) == 0
    path = project / "mona.toml"
    assert path.read_bytes() == b"version = 3\n"
    path.write_text("version = 3\n# notes\n")
    assert cli.main(["init", "--directory", "ignored"]) == 0
    assert path.read_text() == "version = 3\n# notes\n"
    assert str(path) in capsys.readouterr().err
    subdir = project / "subdir"
    subdir.mkdir()
    monkeypatch.chdir(subdir)
    assert cli.main(["init", "--directory", "inputs"]) == 0
    assert tomllib.loads((subdir / "mona.toml").read_text()) == {"version": 3, "directory": "inputs"}


def test_registration_repeat_and_conflict_from_subdirectory(catalog, project, monkeypatch, capsys):
    assert cli.main(["init", "--directory", "inputs"]) == 0
    path = project / "mona.toml"
    path.write_text(path.read_text() + "# notes for my project\n")
    subdir = project / "subdir" / "nested"
    subdir.mkdir(parents=True)
    monkeypatch.chdir(subdir)
    assert add_reads("reads", "ERR11", "--out-dir", "fastq/rnaseq") == 0
    assert capsys.readouterr().out == SUMMARY_HEADER + "\nreads\t2\t3\t10\t1\t1\tfastq/rnaseq\n"
    assert "# notes for my project" in path.read_text()
    lock_file = project / "mona.lock"
    paths = [f["path"] for f in read_lock(lock_file)["datasets"]["reads"]["files"]]
    assert paths == ["fastq/rnaseq/ERR11/first.fq.gz", "fastq/rnaseq/ERR11/second.fq.gz",
                     "fastq/rnaseq/ERR12/unpaired.fq.gz"]
    assert {p.name for p in subdir.iterdir()} == set()
    before = [(p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_ino) for p in (path, lock_file)]
    assert add_reads("reads", "ERR11", "--out-dir", "fastq/rnaseq", "--format", "ena_fastq") == 0
    assert capsys.readouterr().out == SUMMARY_HEADER + "\nreads\t2\t3\t10\t1\t1\tfastq/rnaseq\n"
    assert add_reads("reads", "ERR22", "--out-dir", "other") == 2
    err = capsys.readouterr().err
    assert "accession" in err and "ERR22" in err and "out_dir" in err
    assert "run mona lock --refresh reads" in err
    assert add_url("reads") == 2
    assert "category" in capsys.readouterr().err
    assert len(catalog) == 2
    assert [(p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_ino) for p in (path, lock_file)] == before


def test_registration_summary_and_no_change_lock(catalog, capsys):
    assert cli.main(["init"]) == 0
    assert add_reads("seq") == 0
    assert add_url("targets", "--out", "targets.bed.gz") == 0
    Path("example.txt").write_bytes(b"")
    assert cli.main(["add", "local", "example.txt", "--name", "example"]) == 0
    initial = content()
    initial_calls = list(catalog)
    capsys.readouterr()
    assert cli.main(["lock"]) == 0
    captured = capsys.readouterr()
    assert captured.out == (SUMMARY_HEADER + "\nexample\t\t1\t0\t0\t0\texample.txt\n"
                            "seq\t2\t3\t10\t1\t1\tdata/seq\n"
                            "targets\t\t1\t0\t1\t1\ttargets.bed.gz\n")
    assert "install --pin" in captured.err
    assert content() == initial
    assert catalog == initial_calls
    Path("example.txt").unlink()
    assert cli.main(["lock"]) == 0
    assert content() == initial


def test_search_header_defaults_status_and_query(catalog, capsys):
    assert cli.main(["search", "reads", "ERX11"]) == 0
    captured = capsys.readouterr()
    assert captured.out == (
        "accession\trun\texperiment\tsample\tgeo_sample\tarchive\tformat\tfile\tsize_bytes\tchecksum\tstatus\n"
        f"ERX11\tERR11\tERX11\tSAMEA1\tGSM42\tena\tena_fastq\tread.fq.gz\t0\t{MD5}\tavailable\n"
        "ERX11\tERR12\t\t\t\t\tena_fastq\t\t\t\tunavailable\n"
    )
    assert "ERR12" in captured.err
    assert cli.main(["search", "reference", "human", "--provider", "ensembl", "--taxon", "9606",
                     "--file", "dna/*", "--file", "dna/control*"]) == 0
    assert capsys.readouterr().out == (
        "provider\tspecies\ttaxon\tassembly\trelease\tannotation\tformat\tfile\n"
        "ensembl\thomo_sapiens\t9606\tGRCh38\t116\t116\tfasta\tdna/control.fa.gz\n"
    )
    assert catalog[-1] == ("reference", {"provider": "ensembl", "taxon": 9606,
                                        "files": ["dna/*", "dna/control*"]}, "human")


def test_add_reference_stores_patterns_and_exact_path(catalog):
    assert cli.main(["init"]) == 0
    assert cli.main(["add", "reference", "--provider", "ncbi_refseq", "--assembly", "GCF_002263795.3",
                     "--file", "genome*.gz", "--file", "*.gz", "--name", "genome", "--out", "ref/g.fa.gz"]) == 0
    lock = read_lock(Path("mona.lock"))
    assert lock["datasets"]["genome"]["files"][0]["path"] == "ref/g.fa.gz"
    assert tomllib.loads(Path("mona.toml").read_text())["reference"]["genome"]["files"] == ["genome*.gz", "*.gz"]


def test_add_failures_leave_files_intact(catalog, capsys):
    assert cli.main(["init"]) == 0
    assert add_url("existing", "--out", "some/path") == 0
    before = content()
    assert add_reads("unavailable", "ERR404") == 2
    assert "ERR404" in capsys.readouterr().err
    assert content() == before
    calls = list(catalog)
    assert add_reads("overlap", "ERR11", "--out", "some") == 2
    assert content() == before
    assert catalog == calls


def test_install_preflights_all_selected_and_locks_read_only(project, monkeypatch, capsys):
    assert cli.main(["init"]) == 0
    assert add_url("targets") == 0
    Path("ERR11").write_bytes(b"local")
    assert cli.main(["add", "local", "ERR11", "--name", "reads"]) == 0
    before = content()
    calls = []

    acquire = cli.fetcher._acquire

    def acquire_file(name, dataset, file, root, locate, stop):
        calls.append((name, file["path"], root))
        return acquire(name, dataset, file, root, locate, stop)

    monkeypatch.setattr(cli.fetcher, "_acquire", acquire_file)
    assert cli.main(["install"]) == 2
    err = capsys.readouterr().err
    assert "targets: data/targets/targets.txt" in err and "mona install --pin" in err
    assert not calls
    assert cli.main(["install", "--only", "reads", "--only", "targets"]) == 2
    assert not calls
    assert cli.main(["install", "--only", "nonexistent"]) == 2
    assert "nonexistent" in capsys.readouterr().err
    subdir = project / "subdir"
    subdir.mkdir()
    monkeypatch.chdir(subdir)
    assert cli.main(["install", "--only", "reads", "--jobs", "2"]) == 0
    assert calls == [("reads", "ERR11", project)]
    monkeypatch.chdir(project)
    assert content() == before


def test_check_tsv_without_write_transfer_or_aria2(project, monkeypatch, capsys):
    assert cli.main(["init"]) == 0
    for name in ("good", "bad", "missing"):
        Path(name).write_bytes(b"local")
        assert cli.main(["add", "local", name, "--name", name]) == 0
    assert add_url("pending", "--out", "existing") == 0
    Path("existing").write_bytes(b"unknown origin")
    Path("bad").write_bytes(b"changed")
    Path("missing").unlink()

    def forbidden(*args, **kwargs):
        pytest.fail("offline check must not create a client, save, or install")

    monkeypatch.setattr(cli, "MetadataClient", forbidden)
    monkeypatch.setattr(cli, "_commit", forbidden)
    monkeypatch.setattr(cli.fetcher, "acquire", forbidden)
    before = content()
    filesystem = list(project.rglob("*"))
    capsys.readouterr()
    assert cli.main(["install", "--check"]) == 1
    assert capsys.readouterr().out == (
        "name\tpath\tstatus\tchecksum\n"
        f"bad\tbad\tmismatch\t{digest(b'local')}\n"
        f"good\tgood\tok\t{digest(b'local')}\n"
        f"missing\tmissing\tmissing\t{digest(b'local')}\n"
        "pending\texisting\tunpinned\t\n"
    )
    assert cli.main(["install", "--check", "--only", "good"]) == 0
    assert capsys.readouterr().out == f"name\tpath\tstatus\tchecksum\ngood\tgood\tok\t{digest(b'local')}\n"
    assert content() == before
    assert list(project.rglob("*")) == filesystem


def test_pin_is_saved_before_publication_conflict(monkeypatch, capsys):
    assert cli.main(["init"]) == 0
    assert add_url("a") == 0
    assert add_url("b") == 0
    old_manifest = Path("mona.toml").read_bytes()
    destination = Path("data/a/a.txt")
    destination.parent.mkdir(parents=True)
    destination.write_bytes(b"existing")
    calls = []

    def download(url, archive, file, stop):
        calls.append(file["path"])
        if file["path"] == "data/b/b.txt":
            raise DataError("download failed")
        archive.write_bytes(b"download")

    monkeypatch.setattr(cli.fetcher, "_download", download)
    capsys.readouterr()
    assert cli.main(["install", "--pin"]) == 1
    err = capsys.readouterr().err
    assert "Existing destination conflicts with data/a/a.txt" in err
    assert "remaining unpinned files:\n  b: data/b/b.txt" in err
    saved = read_lock("mona.lock")["datasets"]
    assert saved["a"]["files"][0]["checksum"] == digest(b"download")
    assert saved["a"]["files"][0]["checksum_source"] == "first-acquisition"
    assert "checksum" not in saved["b"]["files"][0]
    assert not Path("data/b/b.txt").exists()
    assert destination.read_bytes() == b"existing"
    assert Path("mona.toml").read_bytes() == old_manifest

    destination.unlink()
    assert cli.main(["install", "--only", "a"]) == 0
    assert destination.read_bytes() == b"download"
    assert sorted(calls) == ["data/a/a.txt", "data/b/b.txt"]


def test_failed_pin_save_publishes_only_previously_pinned_downloads(monkeypatch, capsys):
    assert cli.main(["init"]) == 0
    assert add_url("pinned") == 0
    monkeypatch.setattr(cli.fetcher, "_download", lambda url, archive, file, stop: archive.write_bytes(b"verified"))
    assert cli.main(["install", "--pin"]) == 0
    pinned = Path("data/pinned/pinned.txt")
    pinned.unlink()
    assert add_url("new") == 0
    lock = Path("mona.lock").read_bytes()
    manifest = Path("mona.toml")
    edited = manifest.read_bytes() + b"# external edit\n"

    def download(url, archive, file, stop):
        if file["path"] == "data/new/new.txt":
            archive.write_bytes(b"new bytes")
            manifest.write_bytes(edited)
        else:
            archive.write_bytes(b"verified")

    monkeypatch.setattr(cli.fetcher, "_download", download)
    capsys.readouterr()
    assert cli.main(["install", "--pin"]) == 1
    assert "Cannot save verified digests in mona.lock: project files changed" in capsys.readouterr().err
    assert manifest.read_bytes() == edited
    assert Path("mona.lock").read_bytes() == lock
    assert pinned.read_bytes() == b"verified"
    assert not Path("data/new/new.txt").exists()


def test_recover_between_manifest_and_lock_replacements(monkeypatch, capsys):
    assert cli.main(["init"]) == 0
    Path("sample.txt").write_bytes(b"sample")
    assert cli.main(["add", "local", "sample.txt", "--name", "sample"]) == 0
    before = content()
    replace = cli.os.replace

    def fail_lock(staged, path):
        if path.name == "mona.lock":
            raise OSError("disk error")
        replace(staged, path)

    capsys.readouterr()
    monkeypatch.setattr(cli.os, "replace", fail_lock)
    assert add_url("targets") == 1
    assert "mona.toml saved, lock update failed" in capsys.readouterr().err
    assert Path("mona.lock").read_bytes() == before["mona.lock"]
    assert "targets" in tomllib.loads(Path("mona.toml").read_text())["url"]
    assert cli.main(["install", "--only", "sample"]) == 2
    assert cli.main(["install", "--check"]) == 2
    assert add_url("targets") == 2
    err = capsys.readouterr().err
    assert "targets" in err and "mona lock" in err
    assert Path("mona.lock").read_bytes() == before["mona.lock"]
    monkeypatch.setattr(cli.os, "replace", replace)
    assert cli.main(["lock"]) == 0
    lock = read_lock(Path("mona.lock"))
    assert lock["datasets"]["sample"]["files"][0]["checksum"] == digest(b"sample")
    assert cli.main(["install", "--check", "--only", "sample"]) == 0


@pytest.mark.parametrize("reason", ["invalid mona.lock JSON", "invalid checksum"])
def test_malformed_lock_is_preserved_and_reports_how_to_recover(reason, capsys):
    assert cli.main(["init"]) == 0
    Path("sample.txt").write_bytes(b"sample")
    assert cli.main(["add", "local", "sample.txt", "--name", "sample"]) == 0
    lock = Path("mona.lock")
    if reason == "invalid checksum":
        data = json.loads(lock.read_bytes())
        data["datasets"]["sample"]["files"][0]["checksum"] = "not-a-digest"
        lock.write_text(json.dumps(data), encoding="utf-8")
    else:
        lock.write_bytes(b"{ broken JSON\n")
    before = content()
    capsys.readouterr()
    for command in (["install"], ["install", "--check"], ["install", "--pin"], ["lock"],
                    ["add", "local", "sample.txt", "--name", "sample"]):
        assert cli.main(command) == 2
        err = capsys.readouterr().err
        assert reason in err
        assert "Restore a valid v3 copy of mona.lock" in err
        assert "run mona lock" not in err.lower()
        assert content() == before


def test_external_edit_while_resolving_is_retained(catalog, monkeypatch):
    assert cli.main(["init"]) == 0
    path = Path("mona.toml")
    edited = path.read_text() + "# changed in editor\n"
    resolve = cli.providers.ProviderClient.resolve

    def change_manifest(*args):
        path.write_text(edited)
        return resolve(*args)

    monkeypatch.setattr(cli.providers.ProviderClient, "resolve", change_manifest)
    assert add_reads("seq") == 1
    assert path.read_text() == edited
    assert not Path("mona.lock").exists()


def test_refresh_resolves_only_named_dataset(catalog):
    assert cli.main(["init"]) == 0
    assert add_reads("first") == 0
    assert add_reads("second", "ERR12", "--out-dir", "separate") == 0
    calls = list(catalog)
    assert cli.main(["lock", "--refresh", "missing"]) == 2
    assert catalog == calls
    assert cli.main(["lock", "--refresh", "second"]) == 0
    assert catalog[len(calls):] == [("metadata", True), ("resolve", True, "reads", "second",
                                                      {"accession": "ERR12", "format": "ena_fastq"})]


def test_stale_install_guides_refresh_before_plain_lock_additions(catalog, capsys):
    assert cli.main(["init"]) == 0
    assert add_reads("first", "ERR11") == 0
    manifest = Path("mona.toml")
    manifest.write_text(manifest.read_text().replace("ERR11", "ERR12")
                        + '\n[url.new]\nurl = "https://example.org/fresh"\n')
    before = content()
    calls = list(catalog)
    capsys.readouterr()
    assert cli.main(["install", "--check"]) == 2
    err = capsys.readouterr().err
    assert "first: accession: 'ERR11' -> 'ERR12'" in err and "new: missing from mona.lock" in err
    assert "Run mona lock --refresh first.\nThen run mona lock." in err
    assert cli.main(["lock"]) == 2
    assert "Run mona lock --refresh first." in capsys.readouterr().err
    assert catalog == calls and content() == before
    assert cli.main(["lock", "--refresh", "first"]) == 0
    assert set(read_lock(Path("mona.lock"))["datasets"]) == {"first"}
    assert cli.main(["lock"]) == 0
    assert set(read_lock(Path("mona.lock"))["datasets"]) == {"first", "new"}


def test_direct_metadata_lookup_only_on_registration_and_refresh(catalog, monkeypatch, capsys):
    calls = []

    def direct(metadata, name, spec):
        calls.append((metadata.refresh, name, spec))
        return {"files": [{} if metadata.refresh else {"size_bytes": 0, "checksum": MD5}]}

    monkeypatch.setattr(cli.direct, "resolve_url", direct)
    assert cli.main(["init"]) == 0
    assert add_url("file") == 0
    assert capsys.readouterr().out == SUMMARY_HEADER + "\nfile\t\t1\t0\t0\t0\tdata/file\n"
    locked = content()
    assert add_url("file") == 0
    assert cli.main(["lock"]) == 0
    assert content() == locked
    assert calls == [(False, "file", {"url": "https://example.org/file.txt"})]
    assert cli.main(["lock", "--refresh", "file"]) == 0
    assert calls[-1] == (True, "file", {"url": "https://example.org/file.txt"})
    assert "checksum" not in read_lock(Path("mona.lock"))["datasets"]["file"]["files"][0]


def test_a_selected_install_still_rejects_duplicate_names(monkeypatch, capsys):
    assert cli.main(["init"]) == 0
    assert add_url("sample") == 0
    manifest = Path("mona.toml")
    manifest.write_text(manifest.read_text() + '\n[reads.sample]\naccession = "ERR11"\n')
    before = content()

    def forbidden(*args, **kwargs):
        pytest.fail("invalid project must stop before installing or creating a client")

    monkeypatch.setattr(cli, "MetadataClient", forbidden)
    monkeypatch.setattr(cli.fetcher, "acquire", forbidden)
    assert cli.main(["install", "--pin", "--only", "sample"]) == 2
    assert "[reads.sample]" in (err := capsys.readouterr().err) and "[url.sample]" in err
    assert content() == before


def test_concurrent_additions_are_retained():
    assert cli.main(["init"]) == 0
    statuses = []
    start = threading.Barrier(2)

    def declare(name):
        start.wait(timeout=10)
        statuses.append(add_url(name))

    workers = [threading.Thread(target=declare, args=(name,)) for name in ("first", "second")]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(10)
    assert statuses == [0, 0]
    assert set(tomllib.loads(Path("mona.toml").read_text())["url"]) == {"first", "second"}
    assert set(read_lock(Path("mona.lock"))["datasets"]) == {"first", "second"}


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


def test_invalid_usage_and_help(capsys):
    for args in (["migrate"], ["search", "url"], ["add", "local", "local"],
                 ["add", "local", "local", "--name", "n", "--out", "elsewhere"],
                 ["add", "reads", "ERR11", "--name", "n", "--replace"],
                 ["add", "reference", "--name", "n", "--files", "a", "b"],
                 ["add", "url", "https://example.com/", "--name", "n", "--out", "a", "--out-dir", "b"],
                 ["install", "--pin", "--check"],
                 ["install", "--check", "--jobs", "4"], ["lock", "--refresh"]):
        with pytest.raises(SystemExit) as exc:
            cli.main(args)
        assert exc.value.code == 2
    capsys.readouterr()
    with pytest.raises(SystemExit) as exc:
        cli.main(["install", "--help"])
    assert exc.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "--jobs N maximum simultaneous transfers (default: 4, incompatible with --check)" in help_text


def test_interrupted_search_returns_130(catalog, monkeypatch):
    def interrupt(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli.providers.ProviderClient, "search_reference", interrupt)
    assert cli.main(["search", "reference"]) == 130
