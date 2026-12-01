import json
from copy import deepcopy

import pytest

from mona.models import (
    SpecError,
    dump_lock,
    loads_lock,
    normalize_manifest,
    project_path,
    read_lock,
    read_manifest,
    validate_lock,
)


def manifest(category="reference", name="cow", **spec):
    return {"version": 3, category: {name: spec}}


def make_lock():
    return {
        "lock_version": 3,
        "directory": "data",
        "datasets": {
            "cow": {
                "category": "reference",
                "spec": {"provider": "ncbi_refseq"},
                "resolved": {"provider": "ncbi_refseq", "assembly": "GCF_000000001.1"},
                "files": [{
                    "path": "data/cow/genome/a.gz",
                    "member": "genome/a.gz",
                    "url": "https://example.org/a.gz",
                    "size_bytes": 77,
                    "checksum": "md5:" + "a" * 32,
                }],
            },
        },
    }


def test_manifest_defaults_and_global_names(tmp_path):
    assert normalize_manifest({"version": 3}) == {
        "version": 3, "directory": "data", "reference": {}, "reads": {}, "url": {}, "local": {},
    }
    path = tmp_path / "mona.toml"
    name = "cow genome \N{BLACK STAR}"
    path.write_text(f"version=3\n[reference.'{name}']\nrelease='116'\n", encoding="utf-8")
    assert read_manifest(path)["reference"][name] == {"release": "116"}
    assert normalize_manifest({"version": 3, "directory": "."})["directory"] == "."
    path.write_text("version=3\nversion=3\n")
    with pytest.raises(SpecError):
        read_manifest(path)
    doc = manifest(invalid=True)
    doc["reads"] = {"cow": {"accession": "DRR123", "format": "submitted"}}
    with pytest.raises(SpecError, match=r"duplicate dataset name .*\[reference\.cow\].*\[reads\.cow\]"):
        normalize_manifest(doc)


@pytest.mark.parametrize("prefix", ["GSE", "GSM", "PRJNA", "PRJEB", "PRJDB", "SRP", "ERP", "DRP", "SRX", "ERX", "DRX", "SRR", "ERR", "DRR", "SRS", "ERS", "DRS", "SAMN", "SAMEA", "SAMD"])
def test_supported_accession_classes(prefix):
    spec = {"accession": prefix + "001"}
    assert normalize_manifest(manifest("reads", **spec))["reads"]["cow"] == {**spec, "format": "ena_fastq"}


@pytest.mark.parametrize("doc", [
    {}, {"version": True}, {"version": "3"}, {"version": 3, "root": "x"},
    {"version": 3, "directory": "/not-in-project"},
    manifest(provider="refseq"), manifest(taxon=True), manifest(taxon=0), manifest(release=116),
    manifest(file="a"), manifest(files=[]), manifest(files="x"), manifest(files=["../x"]),
    manifest(annotation=[]), manifest(unknown="x"), manifest(out="../x"), manifest(out="/x"),
    manifest(out="a", out_dir="b"), manifest(out_dir=".mona"),
    manifest("local", path="reads.fq", out="a"), manifest("local", path="reads.fq", out_dir="a"),
    manifest("local", path="mona.lock"), manifest("local", path="mona.toml/child"),
    manifest("reads", accession="SRR1", format="fastq"),
    manifest("reads", accession="SRR1.1", format="sra"), manifest("reads", accession="srr1", format="sra"),
    manifest("reads", accession="GSM001", format="sra", provider="ncbi"),
    manifest("url", url="not a URL"), manifest("url", url="https://user:secret@example.org/file"),
    manifest("url", url="https://example.org/file?X-Amz-Signature=secret"),
])
def test_invalid_declarations(doc):
    with pytest.raises(SpecError):
        normalize_manifest(doc)


@pytest.mark.parametrize("name", ["..", "/one", "a/b", "a\\b", "C:foo", "ab\ncd"])
def test_unsafe_names(name):
    with pytest.raises(SpecError):
        normalize_manifest(manifest(name=name))


@pytest.mark.parametrize("relative", [".mona", ".mona/data/child", ".mona-project.lock", ".mona.lock.stage"])
def test_working_paths_are_reserved(relative):
    with pytest.raises(SpecError, match="reserved project path"):
        normalize_manifest(manifest(out=relative))


def test_path_confinement_and_symlink_aliases(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "outside").symlink_to(tmp_path, target_is_directory=True)
    (project / "alias").symlink_to(project / "incoming", target_is_directory=True)
    (project / "system").symlink_to(project / "mona.lock")
    (project / "loop").symlink_to(project / "loop")
    assert project_path(project, "alias/data.gz") == project / "incoming/data.gz"
    for relative, message in [
        ("outside/escape.gz", "escapes the project"),
        ("system", "reserved project path"),
        ("loop/input", "symlink loop"),
    ]:
        with pytest.raises(SpecError, match=message):
            normalize_manifest(manifest(out=relative), project=project)
    doc = manifest(out="alias/input")
    doc["local"] = {"input": {"path": "incoming/input"}}
    with pytest.raises(SpecError, match="duplicate destination path"):
        normalize_manifest(doc, project=project)
    doc["local"]["input"]["path"] = "incoming"
    with pytest.raises(SpecError, match="ancestor"):
        normalize_manifest(doc, project=project)


def test_known_file_and_dataset_directory_collision():
    doc = manifest(out_dir="shared/child")
    doc["local"] = {"input": {"path": "shared"}}
    with pytest.raises(SpecError, match="file/directory collision"):
        normalize_manifest(doc)


def test_deterministic_json_round_trip(tmp_path):
    lock = make_lock()
    ds = lock["datasets"]["cow"]
    ds["spec"]["files"] = ["genome/*gz"]
    ds["files"].insert(0, {"member": "genome/z.gz", "path": "data/cow/genome/z.gz"})
    lock["datasets"]["a-url"] = {
        "category": "url", "spec": {"url": "https://example.org/feed?file=targets"},
        "files": [{"path": "data/a-url/feed"}],
    }
    serialized = dump_lock(lock)
    assert serialized.endswith("\n")
    parsed = json.loads(serialized)
    assert list(parsed) == ["lock_version", "directory", "datasets"]
    assert list(parsed["datasets"]) == ["a-url", "cow"]
    assert [file["member"] for file in parsed["datasets"]["cow"]["files"]] == ["genome/a.gz", "genome/z.gz"]
    assert dump_lock(parsed) == serialized
    assert dump_lock(dict(reversed(list(lock.items())))) == serialized
    path = tmp_path / "mona.lock"
    path.write_text(serialized, encoding="utf-8")
    assert read_lock(path) == parsed
    assert validate_lock({"lock_version": 3, "directory": "data", "datasets": {}})["datasets"] == {}


def test_duplicate_json_key_is_rejected():
    with pytest.raises(SpecError, match="duplicate JSON key"):
        loads_lock('{"lock_version":3,"directory":"data","datasets":{"cow":{},"cow":{}}}')


@pytest.mark.parametrize("update", [
    {"member": "../a.gz"}, {"member": "c.gz"}, {"member": "genome//a.gz"},
    {"url": "file:///etc/passwd"}, {"url": "https://example.org:999999/a.gz"},
    {"url": "https://example.org/file one"}, {"url": "foo"}, {"url": "https://example.org/\na"},
    {"url": "sdl://SRR1"}, {"url": "https://example.org/file?X-Goog-Signature=secret"},
    {"checksum": "md5:garbage"}, {"checksum": "bsd:123:1"}, {"bsd_sum": [65536, 1]},
    {"bsd_sum": [123, -1]}, {"bsd_sum": [123, True]}, {"bsd_sum": 123},
    {"size_bytes": True}, {"size_bytes": -1}, {"path": "data/cow/../a.gz"},
    {"path": "other/a.gz"}, {"path": "data/cow//a.gz"}, {"path": "/cow/a.gz"},
    {"path": "data/cow/D:archive/a.gz"}, {"path": "data/cow/./a.gz"},
    {"path": "data/cow\\a.gz"}, {"path": "a.gz"}, {"unknown": 5},
])
def test_lock_rejects_invalid_files(update):
    lock = make_lock()
    lock["datasets"]["cow"]["files"][0].update(update)
    with pytest.raises(SpecError):
        validate_lock(lock)


def test_collision_between_resolved_members():
    lock = make_lock()
    files = lock["datasets"]["cow"]["files"]
    files.append(files[0].copy())
    with pytest.raises(SpecError, match="duplicate destination"):
        validate_lock(lock)
    files[1].update(path="data/cow/genome", member="genome")
    with pytest.raises(SpecError, match="ancestor"):
        validate_lock(lock)


def test_missing_digest_and_zero_size_are_valid_and_separate_from_bsd_sum():
    lock = make_lock()
    file = lock["datasets"]["cow"]["files"][0]
    del file["checksum"]
    file["size_bytes"] = 0
    file["bsd_sum"] = [17, 0]
    assert validate_lock(lock) == lock
    file.pop("size_bytes")
    assert validate_lock(lock) == lock


def test_reads_layout_archive_identity_and_optional_stable_url():
    lock = {"lock_version": 3, "directory": "data", "datasets": {
        "seq": {
            "category": "reads",
            "spec": {"accession": "GSE5", "format": "sra", "out_dir": "fastq"},
            "files": [{
                "run": "SRR1", "member": "sub/SRR1.sra", "path": "fastq/SRR1/sub/SRR1.sra", "archive": "ncbi",
                "geo_sample": "GSM2", "experiment": "SRX3", "sample": "SAMN123",
            }],
        },
    }}
    assert validate_lock(lock) == lock
    for update in [
        {"run": "SRR2"}, {"archive": "sdl"}, {"url": "https://example.org/archive?token=secret"},
        {"experiment": "SRR3"}, {"geo_sample": "GSE5"},
    ]:
        changed = deepcopy(lock)
        changed["datasets"]["seq"]["files"][0].update(update)
        with pytest.raises(SpecError):
            validate_lock(changed)


def test_resolved_provider_must_match_the_declared_provider():
    lock = make_lock()
    lock["datasets"]["cow"]["resolved"]["provider"] = "gencode"
    with pytest.raises(SpecError, match="provider disagrees"):
        validate_lock(lock)


def test_local_identity_requires_sha256_and_declared_path():
    lock = {"lock_version": 3, "directory": "data", "datasets": {
        "in": {"category": "local", "spec": {"path": "raw/a"}, "files": [
            {"path": "raw/a", "size_bytes": 0, "checksum": "sha256:" + "0" * 64},
        ]},
    }}
    assert validate_lock(lock) == lock
    file = lock["datasets"]["in"]["files"][0]
    del file["checksum"]
    with pytest.raises(SpecError, match="requires its byte count and SHA-256"):
        validate_lock(lock)
