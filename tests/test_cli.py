import os
import subprocess
import sys
import threading
from pathlib import Path
import tomllib

import httpx
import pytest

from mona import cli
from mona.http import MetadataClient
from mona.models import read_lock


@pytest.fixture(autouse=True)
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MONA_CACHE_DIR", str(tmp_path / "cache"))


@pytest.fixture
def ena(monkeypatch):
    requests = []

    def send(request):
        assert request.url.path.endswith("/filereport")
        target = request.url.params["accession"]
        requests.append(target)
        row = {"run_accession": target, "experiment_accession": "ERX11",
               "fastq_ftp": f"ftp.example.org/{target}.fq.gz",
               "fastq_md5": "5a" * 16, "fastq_bytes": "10"}
        return httpx.Response(200, json=[] if target == "ERR404" else [row])

    monkeypatch.setattr(cli, "MetadataClient", lambda **kw: MetadataClient(transport=httpx.MockTransport(send), **kw))
    return requests


def add(name, accession):
    return cli.main(["add", "reads", name, accession, "--format", "ena_fastq"])


def test_init_add_resolve_comments_install_and_offline(ena, monkeypatch, capsys):
    assert add("missing", "ERR11") == 2
    assert cli.main(["init", "--directory", "inputs"]) == 0
    manifest = Path("mona.toml")
    manifest.write_text(manifest.read_text() + "# notes for my project\n")
    assert cli.main(["init"]) == 2
    assert add("first", "ERR11") == 0
    assert "# notes for my project" in manifest.read_text()
    assert add("first", "ERR22") == 2
    assert not Path("mona.lock").exists()
    assert ena == []
    assert cli.main(["lock"]) == 0
    before = [p.read_bytes() for p in (manifest, Path("mona.lock"))]
    assert cli.main(["lock", "--refresh", "first", "--offline"]) == 0
    assert ena == ["ERR11"]
    assert read_lock(Path("mona.lock"))["packages"][0]["files"][0]["path"] == "first/ERR11/ERR11.fq.gz"

    manifest.write_text(manifest.read_text().replace("ERR11", "ERR12"))
    installed = []
    monkeypatch.setattr(cli.fetcher, "install", lambda lock, root, **kw: installed.append((lock, root, kw)))
    assert cli.main(["install", "--only", "first"]) == 2
    assert ena == ["ERR11"]
    assert Path("mona.lock").read_bytes() == before[1]
    assert cli.main(["lock"]) == 0
    assert not installed
    assert cli.main(["install", "--only", "first", "--jobs", "2"]) == 0
    assert installed[0][1:] == (Path.cwd() / "inputs", {"only": ["first"], "jobs": 2})
    assert installed[0][0]["packages"][0]["accession"] == "ERR12"
    assert cli.main(["install", "--only", "nonexistent"]) == 2
    manifest.write_bytes(b"invalid TOML\xff")
    assert cli.main(["install"]) == 2
    assert len(installed) == 1
    assert capsys.readouterr().out == ""


def test_search_tsv_and_exit_codes(ena, monkeypatch, capsys):
    assert cli.main(["search", "reads", "ERR11", "--format", "ena_fastq"]) == 0
    assert capsys.readouterr().out == "run\tarchive\tformat\tfiles\tsize_bytes\nERR11\tena\tena_fastq\t1\t10\n"
    assert cli.main(["search", "reads", "ERR404", "--format", "ena_fastq"]) == 2
    assert capsys.readouterr().out == "run\tarchive\tformat\tfiles\tsize_bytes\n"
    assert cli.main(["search", "reads", "ERR77", "--offline", "--format", "ena_fastq"]) == 1
    assert "offline" in capsys.readouterr().err
    monkeypatch.setattr(cli.providers, "search_reference", lambda *args: [])
    assert cli.main(["search", "reference", "--provider", "ensembl"]) == 0
    assert capsys.readouterr().out == "provider\trelease\ttaxon\tspecies\tassembly\tannotation\tformat\tfilename\trelative_path\turl\n"

    def interrupt(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli.providers, "search_reference", interrupt)
    assert cli.main(["search", "reference"]) == 130


def test_lock_failure_preserves_previous_lock(ena, monkeypatch):
    assert cli.main(["init"]) == 0
    assert add("first", "ERR11") == 0
    assert cli.main(["lock"]) == 0
    paths = [Path("mona.toml"), Path("mona.lock")]
    previous_lock = paths[1].read_bytes()
    replace = cli.os.replace

    def fail_lock(staged, path):
        if path.name == "mona.lock":
            raise OSError("disk error")
        replace(staged, path)

    monkeypatch.setattr(cli.os, "replace", fail_lock)
    assert add("second", "ERR12") == 0
    assert cli.main(["lock"]) == 1
    assert paths[1].read_bytes() == previous_lock
    assert "second" in tomllib.loads(paths[0].read_text())["reads"]
    assert cli.main(["install", "--only", "first"]) == 2
    assert not Path("data").exists()
    monkeypatch.setattr(cli.os, "replace", replace)
    assert cli.main(["lock"]) == 0
    assert len(read_lock(paths[1])["packages"]) == 2


def test_concurrent_declarations_are_retained(ena):
    assert cli.main(["init"]) == 0
    statuses = []
    start = threading.Barrier(2)

    def declare(name, accession):
        start.wait()
        statuses.append(add(name, accession))

    workers = [threading.Thread(target=declare, args=(name, run))
               for name, run in [("first", "ERR11"), ("second", "ERR12")]]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(10)
    assert statuses == [0, 0]
    assert set(tomllib.loads(Path("mona.toml").read_text())["reads"]) == {"first", "second"}
    assert ena == []
    assert cli.main(["lock"]) == 0
    assert {pkg["name"] for pkg in read_lock(Path("mona.lock"))["packages"]} == {"first", "second"}


def test_refresh_names_use_network_only_for_named_packages(ena):
    assert cli.main(["init"]) == 0
    assert add("first", "ERR11") == 0
    assert add("second", "ERR12") == 0
    assert cli.main(["lock"]) == 0
    path = Path("mona.toml")
    path.write_text(path.read_text().replace("ERR12", "ERR11"))
    assert cli.main(["lock", "--refresh", "first"]) == 0
    assert ena == ["ERR11", "ERR12", "ERR11"]


def test_argparse_rejects_incompatible_options():
    for args in [["add", "reference", "x", "--extract"], ["install", "--locked"], ["install", "--frozen"], ["install", "--jobs", "0"],
                 ["lock", "--refresh"], ["add", "reads", "seq", "ERR11"],
                 ["add", "reference", "ref", "--file", "a", "--files", "b"]]:
        with pytest.raises(SystemExit) as exc:
            cli.main(args)
        assert exc.value.code == 2


def test_reference_add_preserves_cli_filters_and_official_paths(monkeypatch):
    def catalogue(client, spec, query=None):
        assert spec == {"provider": "ensembl", "release": "116", "taxon": 9606,
                        "species": "homo_sapiens", "assembly": "GRCh38", "annotation": "116",
                        "format": "fasta", "files": ["dna/*.fa.gz"]}
        return [
            {"provider": "ensembl", "unit": "116/human", "filename": f"{chrom}.fa.gz",
             "relative_path": f"dna/{chrom}.fa.gz", "url": f"https://example.org/{chrom}.fa.gz",
             "size_bytes": 1000, "checksum": "md5:" + "a" * 32} for chrom in ("1", "2")
        ]

    monkeypatch.setattr(cli.providers, "search_reference", catalogue)
    assert cli.main(["init"]) == 0
    assert cli.main(["add", "reference", "chrom", "--provider", "ensembl", "--release", "116",
                     "--taxon", "9606", "--species", "homo_sapiens", "--assembly", "GRCh38",
                     "--annotation", "116", "--format", "fasta", "--files", "dna/*.fa.gz"]) == 0
    assert cli.main(["lock"]) == 0
    pkg = read_lock(Path("mona.lock"))["packages"][0]
    assert [file["path"] for file in pkg["files"]] == ["chrom/dna/1.fa.gz", "chrom/dna/2.fa.gz"]
    assert pkg["spec"] == tomllib.loads(Path("mona.toml").read_text())["reference"]["chrom"]


def test_external_edit_while_resolving_retained(ena, monkeypatch):
    assert cli.main(["init"]) == 0
    path = Path("mona.toml")
    edited = path.read_text() + "# changed in editor\n"
    resolve = cli.reads.resolve_reads

    def change_manifest(*args):
        path.write_text(edited)
        return resolve(*args)

    monkeypatch.setattr(cli.reads, "resolve_reads", change_manifest)
    assert add("seq", "ERR11") == 0
    assert cli.main(["lock"]) == 1
    assert path.read_text() == edited
    assert not Path("mona.lock").exists()


def _interrupt_add_after_manifest():
    script = """
import os
from pathlib import Path
from mona import cli

replace = os.replace
def interrupt(source, target):
    replace(source, target)
    if Path(target).name == "mona.toml":
        os._exit(83)
cli.os.replace = interrupt
raise SystemExit(cli.main(["add", "reads", "first", "ERR11", "--format", "ena_fastq"]))
"""
    env = dict(os.environ, PYTHONPATH=str(Path(cli.__file__).resolve().parents[1]))
    result = subprocess.run([sys.executable, "-c", script], env=env, timeout=15)
    assert result.returncode == 83


def test_recovery_preserves_manual_edits_after_abrupt_exit(ena):
    assert cli.main(["init"]) == 0
    assert cli.main(["search", "reads", "ERR11", "--format", "ena_fastq"]) == 0
    _interrupt_add_after_manifest()
    assert cli.main(["install"]) == 2
    assert not Path("data").exists()
    manifest = Path("mona.toml")
    edited = manifest.read_text() + "# user edit after interruption\n"
    manifest.write_text(edited)
    assert cli.main(["lock", "--offline"]) == 0
    assert manifest.read_text() == edited
    assert read_lock(Path("mona.lock"))["packages"][0]["name"] == "first"
    assert not Path(".mona-add-transaction").exists()


def test_search_path_can_be_added_directly(monkeypatch, capsys):
    from mona.providers import ensembl

    path = "geneset/genes.gtf.bgz"
    row = {"provider": "ensembl", "unit": "release/human", "filename": "genes.gtf.bgz",
           "relative_path": path, "url": "https://example.org/" + path, "size_bytes": 42, "checksum": "md5:" + "a" * 32}
    monkeypatch.setattr(ensembl, "search", lambda *args: [row])
    assert cli.main(["search", "reference", "--provider", "ensembl"]) == 0
    header, values = capsys.readouterr().out.splitlines()
    selected = dict(zip(header.split("\t"), values.split("\t")))["relative_path"]
    assert cli.main(["init"]) == 0
    assert cli.main(["add", "reference", "genes", "--provider", "ensembl", "--file", selected]) == 0
    assert cli.main(["lock"]) == 0
    assert read_lock(Path("mona.lock"))["packages"][0]["files"][0]["path"] == "genes/" + path
    assert not Path("data").exists()
