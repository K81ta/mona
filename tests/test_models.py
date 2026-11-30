import tomllib
from copy import deepcopy

import pytest

from mona.models import (
    SpecError,
    dump_lock,
    normalize_manifest,
    read_lock,
    read_manifest,
    validate_lock,
)


def manifest(category="reference", name="cow", **spec):
    return {"version": 1, category: {name: spec}}


def make_lock():
    return {
        "lock_version": 1,
        "directory": "data",
        "packages": [{
            "category": "reference", "name": "cow", "provider": "ncbi_refseq",
            "spec": {"provider": "ncbi_refseq", "extract": False},
            "files": [{
                "path": "cow/genome/a.gz", "filename": "a.gz", "url": "https://example.org/a.gz",
                "size_bytes": 77, "extract": False,
            }],
        }],
    }


def test_manifest_defaults_and_global_names(tmp_path):
    assert normalize_manifest({"version": 1}) == {
        "version": 1, "directory": "data", "reference": {}, "reads": {},
    }
    path = tmp_path / "mona.toml"
    name = "cow genome \N{BLACK STAR}"
    path.write_text(f"version=1\n[reference.'{name}']\nrelease='116'\n")
    assert read_manifest(path)["reference"][name] == {"release": "116", "extract": False}
    assert normalize_manifest({"version": 1, "directory": "/external/data"})["directory"] == "/external/data"
    path.write_text("version=1\nversion=1\n")
    with pytest.raises(SpecError):
        read_manifest(path)
    doc = manifest()
    doc["reads"] = {"cow": {"accession": "DRR123", "format": "submitted"}}
    with pytest.raises(SpecError, match="duplicate"):
        normalize_manifest(doc)


@pytest.mark.parametrize("prefix", ["GSE", "GSM", "PRJNA", "PRJEB", "PRJDB", "SRP", "ERP", "DRP", "SRX", "ERX", "DRX", "SRR", "ERR", "DRR", "SAMN", "SAMEA", "SAMD"])
def test_supported_accession_classes(prefix):
    spec = {"accession": prefix + "001", "format": "ena_fastq"}
    assert normalize_manifest(manifest("reads", **spec))["reads"]["cow"] == {**spec, "extract": False}


@pytest.mark.parametrize("doc", [
    {}, {"version": True}, {"version": "1"}, {"version": 2}, {"version": 1, "root": "x"},
    manifest(provider="refseq"), manifest(taxon=True), manifest(taxon=0), manifest(release=116),
    manifest(file="a", files=["b"]), manifest(files=[]), manifest(files="x"), manifest(files=["../x"]),
    manifest(file="/a"), manifest(extract="false"), manifest(annotation=[]), manifest(unknown="x"),
    manifest("reads", accession="SRR1"), manifest("reads", accession="SRR1", format="fastq"),
    manifest("reads", accession="SRR1.1", format="sra"), manifest("reads", accession="srr1", format="sra"),
    manifest("reads", accession="GSM001", format="sra", provider="ncbi"),
])
def test_invalid_declarations(doc):
    with pytest.raises(SpecError):
        normalize_manifest(doc)


@pytest.mark.parametrize("name", [".tmp", "..", "/one", "a/b", "a\\b", "C:foo", "ab\ncd"])
def test_unsafe_names(name):
    with pytest.raises(SpecError):
        normalize_manifest(manifest(name=name))


def test_roundtrip_lock(tmp_path):
    lock = make_lock()
    lock["packages"][0]["spec"]["files"] = ["genome/*gz"]
    text = dump_lock(lock)
    assert tomllib.loads(text) == lock
    path = tmp_path / "mona.lock"
    path.write_text(text)
    assert read_lock(path) == lock
    assert validate_lock({"lock_version": 1, "directory": "data", "packages": []})["packages"] == []


@pytest.mark.parametrize("update", [
    {"filename": "../x"}, {"filename": "c.gz"}, {"extract": 0},
    {"url": "file:///etc/passwd"}, {"url": "https://example.org:999999/a.gz"},
    {"url": "https://example.org/file one"}, {"url": "foo"}, {"url": "https://example.org/\na"}, {"url": "sdl://SRR1"},
    {"checksum": "md5:garbage"}, {"checksum": "bsd:65536:1"},
    {"size_bytes": True}, {"size_bytes": -1}, {"path": "cow/../a.gz"},
    {"path": "other/a.gz"}, {"path": "cow//a.gz"}, {"path": "/cow/a.gz"}, {"path": "cow/D:archive/a.gz"},
    {"path": "cow/./a.gz"}, {"path": "cow\\a.gz"}, {"path": "a.gz"}, {"unknown": 5},
])
def test_lock_rejects_invalid_files(update):
    lock = make_lock()
    lock["packages"][0]["files"][0].update(update)
    with pytest.raises(SpecError):
        validate_lock(lock)


def test_path_and_package_collisions():
    lock = make_lock()
    package = lock["packages"][0]
    lock["packages"].append(deepcopy(package))
    with pytest.raises(SpecError, match="duplicate package"):
        validate_lock(lock)
    lock["packages"].pop()
    file = package["files"][0]
    package["files"].append(file.copy())
    with pytest.raises(SpecError, match="duplicate destination"):
        validate_lock(lock)
    package["files"][1].update(path="cow/genome", filename="genome")
    with pytest.raises(SpecError, match="ancestor"):
        validate_lock(lock)


def test_size_or_checksum():
    lock = make_lock()
    file = lock["packages"][0]["files"][0]
    del file["size_bytes"]
    with pytest.raises(SpecError, match="size_bytes or checksum"):
        validate_lock(lock)
    for digest in ["bsd:65535:77", "md5:" + "aB" * 16, "sha256:" + "ab" * 32]:
        file["checksum"] = digest
        assert validate_lock(lock) == lock


@pytest.mark.parametrize("extension", ["gz", "bgz", "GZ"])
def test_extracted_paths_follow_gzip_source(extension):
    lock = make_lock()
    package = lock["packages"][0]
    package["spec"]["extract"] = True
    file = package["files"][0]
    file.update(filename=f"a.{extension}", path="cow/genome/a", extract=True)
    assert validate_lock(lock) == lock
    file.update(path=f"cow/genome/a.{extension}")
    with pytest.raises(SpecError):
        validate_lock(lock)


def test_reads_layout_and_sdl_identity():
    lock = make_lock()
    package = lock["packages"][0]
    spec = {"accession": "GSE5", "format": "sra", "extract": False}
    package.update(name="seq", category="reads", provider="ena", accession="GSE5", format="sra", spec=spec)
    file = package["files"][0]
    file.update(filename="SRR1.sra", path="seq/SRR1/SRR1.sra", url="sdl://SRR1",
                run="SRR1", geo_sample="GSM2", experiment="SRX3")
    assert validate_lock(lock) == lock
    for update in [{"run": "SRR2"}, {"url": "sdl://SRR2"}, {"experiment": "SRR3"}, {"geo_sample": "GSE5"}]:
        changed = deepcopy(lock)
        changed["packages"][0]["files"][0].update(update)
        with pytest.raises(SpecError):
            validate_lock(changed)


def test_resolved_provider_must_match_the_declared_provider():
    lock = make_lock()
    lock["packages"][0]["provider"] = "gencode"
    with pytest.raises(SpecError, match="provider disagrees"):
        validate_lock(lock)
