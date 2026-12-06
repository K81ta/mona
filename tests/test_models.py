import json
from pathlib import Path

import pytest

from mona.models import (
    SpecError,
    destination_collisions,
    loads_lock,
    loads_manifest,
    project_path,
    read_lock,
    read_manifest,
    serialize_lock,
    validate_destinations,
    validate_entries,
    validate_placement,
)

LOCAL = {"kind": "local"}
URL = {"kind": "url", "url": "https://example.org/feed?file=targets", "checksum": "md5:" + "a" * 32}
READS = {"kind": "reads", "archive": "ena", "run": "SRR1039508", "distribution": "ena_fastq",
         "member": "SRR1039508_1.fastq.gz"}
REFSEQ = {"kind": "reference", "provider": "ncbi_refseq",
          "assembly": "GCF_000000001.1", "member": "genome/a.gz"}
GENCODE = {"kind": "reference", "provider": "gencode", "release": "M38", "member": "a.gtf.gz"}
NUMBERED = {"kind": "reference", "provider": "ensembl", "release": "116", "species": "bos_taurus",
            "assembly": "ARS-UCD2.0", "member": "fasta/bos_taurus/a.gz"}
INTEGRATED = {"kind": "reference", "provider": "ensembl", "release": "2025-09", "assembly": "GCA_000001405.29",
              "annotation_provider": "ensembl", "build": "2025_09", "member": "genome/a.gz"}
SHA256 = "a" * 64


def entry(out="data/file", source=LOCAL):
    return {"out": out, "source": source}


def record(source=LOCAL, size_bytes=77, sha256=SHA256):
    return {"source": source, "size_bytes": size_bytes, "sha256": sha256}


def lock_json(files):
    return json.dumps({"lock_version": 5, "files": files}).encode()


def test_manifest_reads_one_file_per_entry(tmp_path):
    path = tmp_path / "mona.toml"
    path.write_text(
        """
        version = 5

        [[input]]
        out = "data/cow genome ★"
        source = { kind = "local" }

        [[input]]
        out = "data/copy"
        [input.source]
        kind = "local"

        [[input]]
        out = "reads/renamed.fastq.gz"
        source = { kind = "reads", archive = "ena", run = "SRR1039508", distribution = "ena_fastq", member = "SRR1039508_1.fastq.gz" }
        """,
        encoding="utf-8",
    )
    assert read_manifest(path) == {"data/cow genome ★": LOCAL, "data/copy": LOCAL, "reads/renamed.fastq.gz": READS}
    assert loads_manifest(b"version = 5\ninput = []") == {}
    assert loads_manifest(b'version = 5\ninput = [{ out = "a", source = { kind = "local" } }]') == {"a": LOCAL}


@pytest.mark.parametrize(("manifest", "message"), [
    (b"", "missing required fields: input, version"),
    (b"input = []", "missing required fields: version"),
    (b"version = 5", "missing required fields: input"),
    (b'version = 4\ndirectory = "inputs"', r"manifest\.version must be integer 5 \(format 4 is unsupported\)"),
    (b"version = 3\ninput = []", r"manifest\.version must be integer 5"),
    (b"version = 6\ninput = []", r"manifest\.version must be integer 5"),
    (b"version = true\ninput = []", r"manifest\.version must be integer 5"),
    (b"version = 5.0\ninput = []", r"manifest\.version must be integer 5"),
    (b'version = "5"\ninput = []', r"manifest\.version must be integer 5"),
    (b'version = 5\ninput = []\ndirectory = "inputs"', "unknown keys: directory"),
    (b"version = 5\ninput = {}\n", "array of tables"),
    (b"version = 5\ninput = [1]", "must be an object or table"),
    (b"version = 5\ninput = []\ninput = []", "invalid mona.toml"),
    (b"input = [\xff]", "invalid mona.toml"),
    (b'version = 5\n[[input]]\nsource = {kind = "local"}', "missing required fields: out"),
    (b'version = 5\n[[input]]\nout = "a"\npath = "b"', "unknown keys: path.*missing required fields: source"),
])
def test_manifest_schema_and_toml_errors(manifest, message):
    with pytest.raises(SpecError, match=message):
        loads_manifest(manifest)


@pytest.mark.parametrize("source", [
    LOCAL,
    URL,
    READS,
    REFSEQ,
    GENCODE,
    NUMBERED,
    INTEGRATED,
    {**REFSEQ, "annotation": "GCF_000000001.1-RS_2024_08"},
    {**READS, "distribution": "sra", "member": "SRR1039508.sra"},
    {**READS, "distribution": "submitted", "member": "author/nested-reads.fq.gz"},
    {**READS, "archive": "ncbi", "distribution": "submitted", "member": "author-reads.fq.gz"},
    {**READS, "archive": "ncbi", "run": "DRR1", "distribution": "sra", "member": "DRR1.sra"},
    {**REFSEQ, "provider": "ncbi_genbank", "assembly": "GCA_000000001.1"},
])
def test_manifest_and_lock_accept_same_source_schema(source):
    assert validate_entries(iter([entry(source=source)])) == {"data/file": source}
    assert loads_lock(lock_json({"data/file": record(source)})) == {"data/file": record(source)}


@pytest.mark.parametrize(("source", "message"), [
    ([], "must be an object or table"),
    ({}, "missing required fields: kind"),
    ({"kind": "geo"}, r"\.kind must be one of"),
    ({"kind": "local", "path": "a"}, "unknown keys: path"),
    ({"kind": "url"}, "missing required fields: url"),
    ({**URL, "url": "not a URL"}, "shareable"),
    ({**URL, "url": "file:///etc/passwd"}, "shareable"),
    ({**URL, "url": "https://example.org:999999/file"}, "shareable"),
    ({**URL, "url": "https://example.org/file one"}, "shareable"),
    ({**URL, "url": "https://example.org/\na"}, "shareable"),
    ({**URL, "url": "https://example.org/file#fragment"}, "shareable"),
    ({**URL, "url": "https://user:secret@example.org/file"}, "shareable"),
    ({**URL, "url": "https://example.org/file?X-Amz-Signature=secret"}, "shareable"),
    ({**URL, "checksum": "md5:garbage"}, "invalid checksum"),
    ({**READS, "archive": "sdl"}, r"\.archive must be one of"),
    ({**READS, "run": "GSE123"}, r"invalid .*\.run"),
    ({**READS, "run": "srr1039508"}, r"invalid .*\.run"),
    ({**READS, "distribution": "fastq"}, r"\.distribution must be one of"),
    ({**READS, "archive": "ncbi"}, r"\.distribution must be one of submitted, sra"),
    ({**READS, "member": "../file.gz"}, r"unsafe .*\.member"),
    ({**READS, "member": "nested//file.gz"}, r"unsafe .*\.member"),
    ({**READS, "format": "ena_fastq"}, "unknown keys: format"),
    ({**READS, "geo_sample": "GSM123"}, "unknown keys: geo_sample"),
    ({**READS, "url": "https://example.org/run.sra"}, "unknown keys: url"),
    ({**REFSEQ, "provider": "refseq"}, r"\.provider must be one of"),
    ({**REFSEQ, "provider": "ncbi_genbank"}, r"\.assembly must be a versioned GCA assembly"),
    ({**REFSEQ, "assembly": "GCF_000000001"}, r"\.assembly must be a versioned GCF assembly"),
    ({**REFSEQ, "url": "https://example.org/file"}, "unknown keys: url"),
    ({**REFSEQ, "member": "nested//file.gz"}, r"unsafe .*\.member"),
    ({**REFSEQ, "taxon": 9606}, "unknown keys: taxon"),
    ({**REFSEQ, "release": "2025-09-02"}, "unknown keys: release"),
    ({**NUMBERED, "release": "latest"}, r"\.release must identify a versioned ensembl release"),
    ({**NUMBERED, "release": 116}, r"\.release must be a nonempty string"),
    ({**NUMBERED, "species": "Bos taurus"}, r"\.species must be an Ensembl species key"),
    ({key: value for key, value in NUMBERED.items() if key != "assembly"}, "missing required fields: assembly"),
    ({**INTEGRATED, "assembly": "GRCh38.p14"}, r"\.assembly must be a versioned GCA or GCF assembly"),
    ({**INTEGRATED, "release": "2025-13"}, r"\.release must identify a versioned ensembl release"),
    ({**INTEGRATED, "build": "latest"}, r"\.build must be an Ensembl integrated build"),
    ({**INTEGRATED, "annotation_provider": "other/ensembl"}, r"unsafe .*\.annotation_provider"),
    ({**INTEGRATED, "annotation": "2025_09"}, "unknown keys: annotation"),
    ({key: value for key, value in INTEGRATED.items() if key != "build"}, "missing required fields: build"),
    ({**GENCODE, "release": "latest"}, r"\.release must identify a versioned gencode release"),
    ({**GENCODE, "distribution": "gencode:mouse:M38"}, "unknown keys: distribution"),
    ({**GENCODE, "distribution": "gencode:mouse:M37"}, "unknown keys: distribution"),
    ({**GENCODE, "assembly": "GRCm39", "species": "mouse"}, "unknown keys: assembly, species"),
])
def test_manifest_and_lock_reject_same_invalid_sources(source, message):
    with pytest.raises(SpecError, match=message):
        validate_entries([entry(source=source)])
    with pytest.raises(SpecError, match=message):
        loads_lock(lock_json({"data/file": record(source)}))


@pytest.mark.parametrize("out", [
    "", ".", "..", "/one", "a/./b", "a/../b", "a//b", "a\\b", "C:foo", "ab\ncd",
    "a/con.txt", "a/ends.", "a/ends ", "a/*b",
])
def test_unsafe_destinations(out):
    with pytest.raises(SpecError):
        validate_entries([entry(out)])
    with pytest.raises(SpecError):
        loads_lock(lock_json({out: record()}))


@pytest.mark.parametrize("out", [
    ".mona.lock.stage", ".mona.toml.stage", "mona.lock", "MONA.TOML/child",
    ".mona-stage-abc", "data/.mona-stage-abc", "data/.mona-stage-abc/child",
])
def test_working_paths_are_reserved(out):
    with pytest.raises(SpecError, match="reserved project path"):
        validate_entries([entry(out)])
    with pytest.raises(SpecError, match="reserved project path"):
        loads_lock(lock_json({out: record()}))


def test_previous_workspace_metadata_names_are_available_to_inputs():
    paths = (".mona/file", ".mona-project.lock", "data/mona.toml")
    assert validate_entries(map(entry, paths)) == dict.fromkeys(paths, LOCAL)


def test_duplicate_and_ancestor_destinations():
    with pytest.raises(SpecError, match="duplicate destination path"):
        validate_entries([entry("data/a"), entry("data/a")])
    with pytest.raises(SpecError, match="'data/a' is an ancestor of 'data/a/b'"):
        validate_entries([entry("data/a/b"), entry("data/a")])
    with pytest.raises(SpecError, match="'data/a' is an ancestor of 'data/a/b'"):
        loads_lock(lock_json({"data/a/b": record(), "data/a": record()}))


def test_collision_pairs_cover_aliases_and_ancestors():
    paths = {
        "ancestor": Path("data"),
        "also/ancestor": Path("data"),
        "child": Path("data/member"),
        "also/child": Path("data/member"),
        "another/child": Path("data/member"),
        "separate": Path("other"),
    }
    collisions = list(destination_collisions(paths))
    assert collisions == [
        ("ancestor", "also/ancestor", "duplicate"),
        ("child", "also/child", "duplicate"),
        ("child", "another/child", "duplicate"),
        ("ancestor", "child", "ancestor"),
    ]


def test_path_confinement_and_symlink_aliases(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "outside").symlink_to(tmp_path, target_is_directory=True)
    (project / "alias").symlink_to(project / "incoming", target_is_directory=True)
    (project / "root-alias").symlink_to(project, target_is_directory=True)
    (project / "system").symlink_to(project / "mona.lock")
    (project / "loop").symlink_to(project / "loop")
    assert project_path(project, "alias/data.gz") == project / "incoming/data.gz"
    assert validate_destinations(["alias/data.gz"], project=project) == {
        "alias/data.gz": project / "incoming/data.gz"
    }
    for relative, message in [
        ("outside/escape.gz", "escapes the project"),
        ("root-alias", "resolves to the project directory"),
        ("system", "reserved project path"),
        ("loop/input", "symlink loop"),
    ]:
        with pytest.raises(SpecError, match=message):
            validate_entries([entry(relative)], project=project)
        with pytest.raises(SpecError, match=message):
            loads_lock(lock_json({relative: record()}), project=project)
    with pytest.raises(SpecError, match="duplicate destination path"):
        validate_entries([entry("alias/input"), entry("incoming/input")], project=project)
    with pytest.raises(SpecError, match="duplicate destination path"):
        loads_lock(lock_json({"alias/input": record(), "incoming/input": record()}), project=project)
    with pytest.raises(SpecError, match="ancestor"):
        validate_entries([entry("alias/input"), entry("incoming")], project=project)
    with pytest.raises(SpecError, match="ancestor"):
        loads_lock(lock_json({"alias/input": record(), "incoming": record()}), project=project)


def test_registration_rejects_incompatible_filesystem_placement(tmp_path):
    (tmp_path / "file").touch()
    (tmp_path / "directory").mkdir()
    validate_placement(tmp_path, "file")
    validate_placement(tmp_path, "directory/missing/file")
    with pytest.raises(SpecError, match="not a regular file"):
        validate_placement(tmp_path, "directory")
    with pytest.raises(SpecError, match="non-directory parent"):
        validate_placement(tmp_path, "file/missing")


def test_normalization_preserves_literal_url_and_path_and_lowercases_digests():
    url = "HTTPS://example.org/FILE%2Ex?file=Data"
    raw = f'''version = 5
    input = [{{out = "Data", source = {{checksum = "md5:{"A" * 32}", url = "{url}", kind = "url"}}}}]
    '''
    source = {"kind": "url", "url": url, "checksum": "md5:" + "a" * 32}
    assert loads_manifest(raw) == {"Data": source}
    raw_record = record({**source, "checksum": "md5:" + "A" * 32}, sha256=SHA256.upper())
    assert loads_lock(lock_json({"Data": raw_record})) == {"Data": record(source)}
    assert serialize_lock({"Data": raw_record}) == serialize_lock({"Data": record(source)})


def test_deterministic_json_round_trip(tmp_path):
    files = {"data/β.gz": record(REFSEQ), "a-url": record(URL), "empty": record(size_bytes=0)}
    serialized = serialize_lock(files)
    assert serialized.endswith("\n")
    parsed = json.loads(serialized)
    assert list(parsed) == ["lock_version", "files"]
    assert parsed["lock_version"] == 5
    assert list(parsed["files"]) == ["a-url", "data/β.gz", "empty"]
    assert parsed["files"] == files
    assert list(parsed["files"]["a-url"]) == ["source", "size_bytes", "sha256"]
    assert list(parsed["files"]["a-url"]["source"]) == ["kind", "url", "checksum"]
    assert list(parsed["files"]["data/β.gz"]["source"]) == ["kind", "provider", "assembly", "member"]
    reversed_fields = {
        out: dict(reversed(list({**row, "source": dict(reversed(list(row["source"].items())))}.items())))
        for out, row in reversed(list(files.items()))
    }
    assert serialize_lock(reversed_fields) == serialized
    path = tmp_path / "mona.lock"
    path.write_text(serialized, encoding="utf-8")
    assert read_lock(path) == files
    assert serialize_lock(loads_lock(serialized)) == serialized
    assert loads_lock(b'{"files": {}, "lock_version": 5}') == {}


@pytest.mark.parametrize(("lock", "message"), [
    (b"", "invalid mona.lock JSON"),
    (b"[]", "must be an object or table"),
    (b"{}", "missing required fields: files, lock_version"),
    (b'{"files": {}}', "missing required fields: lock_version"),
    (b'{"lock_version": 5}', "missing required fields: files"),
    (b'{"lock_version": 4, "datasets": {}}', r"lock\.lock_version must be integer 5 \(format 4 is unsupported\)"),
    (b'{"lock_version": 3, "files": {}}', r"lock\.lock_version must be integer 5"),
    (b'{"lock_version": 6, "files": {}}', r"lock\.lock_version must be integer 5"),
    (b'{"lock_version": true, "files": {}}', r"lock\.lock_version must be integer 5"),
    (b'{"lock_version": 5.0, "files": {}}', r"lock\.lock_version must be integer 5"),
    (b'{"lock_version": "5", "files": {}}', r"lock\.lock_version must be integer 5"),
    (b'{"lock_version": 5, "files": {}, "datasets": {}}', "unknown keys: datasets"),
    (b'{"lock_version": 5, "files": []}', "must be an object or table"),
    (b'{"lock_version": 5, "files": {"a": {}}}', "missing required fields: sha256, size_bytes, source"),
    (b'{"lock_version": 5, "lock_version": 5, "files": {}}', "duplicate JSON key"),
    (b'{"lock_version": 5, "files": {}, "files": {}}', "duplicate JSON key"),
    (b'{"lock_version": 5, "files": {"a": {}, "a": {}}}', "duplicate JSON key"),
    (b'{"lock_version": 5, "files": {"a": {"source": {"kind": "local", "kind": "url"}}}}', "duplicate JSON key"),
    (b'{"lock_version": 5, "files": {"a": {"size_bytes": NaN}}}', "invalid JSON constant"),
    (b'{"lock_version": 5, "files": {"a": {"size_bytes": Infinity}}}', "invalid JSON constant"),
])
def test_lock_json_and_schema_errors(lock, message):
    with pytest.raises(SpecError, match=message):
        loads_lock(lock)


@pytest.mark.parametrize(("field", "value", "message"), [
    ("size_bytes", True, "nonnegative integer"),
    ("size_bytes", -1, "nonnegative integer"),
    ("size_bytes", 1.5, "nonnegative integer"),
    ("sha256", "a" * 63, "64 hex digits"),
    ("sha256", "sha256:" + SHA256, "64 hex digits"),
    ("sha256", None, "64 hex digits"),
    ("path", "data/file", "unknown keys: path"),
    ("checksum", "md5:" + "a" * 32, "unknown keys: checksum"),
])
def test_lock_rejects_invalid_record(field, value, message):
    with pytest.raises(SpecError, match=message):
        loads_lock(lock_json({"data/file": {**record(), field: value}}))
