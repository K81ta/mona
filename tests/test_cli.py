import hashlib
import json
import os
import re
import threading
import tomllib
from importlib.metadata import version
from pathlib import Path

import httpx
import pytest

from mona import cli, fetcher, models, operations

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


@pytest.fixture
def zenodo(monkeypatch):
    record = 1256592
    root = f"https://zenodo.org/api/records/{record}"
    resources = {
        root: {"id": record, "access": {"record": "public", "files": "public", "status": "open"}},
        f"{root}/files": {"entries": [{
            "key": "data.txt", "size": 4, "checksum": "md5:" + "a" * 32,
            "status": "completed", "links": {"content": f"{root}/files/data.txt/content"},
        }]},
    }
    init = httpx.Client.__init__

    def with_transport(self, *args, **kwargs):
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json=resources[str(request.url)]))
        init(self, *args, **(kwargs | {"transport": transport}))

    monkeypatch.setattr(httpx.Client, "__init__", with_transport)


def preview_rows(capsys):
    header, *lines = capsys.readouterr().out.splitlines()
    assert header == "out\taction\tsource\tchanges"
    substitutions = {"\\": "\\", "t": "\t", "r": "\r", "n": "\n"}

    def unescape(value):
        return re.sub(r"\\([\\trn])", lambda match: substitutions[match[1]], value)

    rows = []
    for line in lines:
        out, action, source, changes = map(unescape, line.split("\t"))
        rows.append((out, action, json.loads(source), changes))
    return rows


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


def test_add_bootstraps_before_files_exist_and_rejects_redeclaration(project, monkeypatch, capsys):
    monkeypatch.setattr(cli, "MetadataClient", forbidden)
    monkeypatch.setattr(fetcher, "measure", forbidden)
    args = ["add", "fastq/reads.fastq.gz", "metadata.tsv"]
    assert cli.main(args) == 0
    assert capsys.readouterr().out == "out\nfastq/reads.fastq.gz\nmetadata.tsv\n"
    assert manifest() == [{"out": out, "source": {"kind": "local"}} for out in args[1:]]
    nested = project / "nested"
    nested.mkdir()
    original = MANIFEST.stat()
    monkeypatch.chdir(nested)
    assert cli.main(args) == 2
    assert "fastq/reads.fastq.gz" in capsys.readouterr().err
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
    assert cli.main(["add", "new"]) == 0
    assert manifest()[-1] == {"out": "new", "source": {"kind": "local"}}
    assert "version = 6 # schema notes" in MANIFEST.read_text()
    assert "# list notes" in MANIFEST.read_text()


@pytest.mark.parametrize("initial", [
    'input = [{out = "sample", source = {kind = "url", url = "https://example.org/input.txt"}}] # notes\n',
    '[[input]]\nout = "sample"\nsource = {kind = "url", url = "https://example.org/input.txt"} # notes\n',
    '[[input]]\nout = "sample"\n[input.source]\nkind = "url" # notes\nurl = "https://example.org/input.txt"\n',
])
def test_replace_previews_source_edit_and_preserves_comments(initial, monkeypatch, capsys):
    before = "version = 6\n" + initial
    MANIFEST.write_text(before)
    Path("sample").write_bytes(b"unchanged")
    LOCK.write_bytes(b"never read")
    monkeypatch.setattr(cli, "MetadataClient", forbidden)
    monkeypatch.setattr(fetcher, "measure", forbidden)
    monkeypatch.setattr(fetcher, "sync", forbidden)
    monkeypatch.setattr(cli, "lock_fingerprint", forbidden)
    monkeypatch.setattr(operations, "_lock", forbidden)
    assert cli.main(["add", "--dry-run", "sample", "other"]) == 2
    assert "sample" in capsys.readouterr().err
    assert cli.main(["replace", "sample", "local", "--dry-run"]) == 0
    preview, = preview_rows(capsys)
    assert preview[:3] == ("sample", "replace", {"kind": "local"})
    assert "kind:" in preview[3]
    assert MANIFEST.read_text() == before
    assert cli.main(["replace", "sample", "local"]) == 0
    assert "# notes" in MANIFEST.read_text()
    assert manifest() == [{"out": "sample", "source": {"kind": "local"}}]
    assert LOCK.read_bytes() == b"never read"
    assert Path("sample").read_bytes() == b"unchanged"
    assert not Path("other").exists()


def test_replace_emits_canonical_zenodo_fields_and_preserves_annotated_values(zenodo):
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
    assert cli.main(["replace", "sample", "zenodo:1256592", "--file", "data.txt"]) == 0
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
    monkeypatch.setattr(fetcher, "measure", forbidden)
    monkeypatch.setattr(fetcher, "sync", forbidden)
    override = ["--project", str(root), "add"]
    selection = ["data/sample"]
    capsys.readouterr()
    assert cli.main([*override, "--dry-run", *selection]) == 0
    assert preview_rows(capsys) == [("data/sample", "add", {"kind": "local"}, "")]
    assert not list(root.iterdir())
    assert manifest() == []
    assert cli.main([*override, *selection]) == 0
    assert tomllib.loads((root / MANIFEST).read_text())["input"] == [
        {"out": "data/sample", "source": {"kind": "local"}},
    ]
    assert not (root / "data").exists()
    assert manifest() == []


def test_dry_run_source_is_json_after_unescaping_stdout(capsys):
    quoted_url = f'{URL}?label="ß"'
    checksum = "md5:" + "A" * 32
    out = "data/input.txt"
    expected = {"kind": "url", "url": quoted_url, "checksum": checksum.lower()}
    assert cli.main(["add", quoted_url, "--checksum", checksum, "--out", out, "--dry-run"]) == 0
    assert preview_rows(capsys) == [(out, "add", expected, "")]
    assert not MANIFEST.exists()

    assert cli.main(["add", out]) == 0
    before = MANIFEST.read_bytes()
    capsys.readouterr()
    assert cli.main(["replace", out, quoted_url, "--checksum", checksum, "--dry-run"]) == 0
    preview, = preview_rows(capsys)
    assert preview[:3] == (out, "replace", expected)
    assert MANIFEST.read_bytes() == before
    assert cli.main(["replace", out, quoted_url, "--checksum", checksum]) == 0
    assert manifest() == [{"out": out, "source": expected}]


@pytest.mark.parametrize("command", ["add", "replace"])
def test_dry_run_source_preserves_literal_backslash_in_reference_value(command, monkeypatch, capsys):
    out, member = "reference.gtf.gz", "release/reference.gtf.gz"
    expected = {
        "kind": "reference", "provider": "ensembl", "release": "116",
        "species": "homo_sapiens", "assembly": 'Reference"\\v1', "member": member,
    }

    def inventory(self, spec, *, diagnostic):
        assert spec == {"provider": "ensembl", "species": "homo_sapiens", "release": "116"}
        return [({"file": member}, expected)]

    monkeypatch.setattr(cli.providers.ProviderClient, "reference_inventory", inventory)
    archive = "ensembl:116/homo_sapiens"
    if command == "replace":
        assert cli.main(["add", out]) == 0
        before = MANIFEST.read_bytes()
        capsys.readouterr()
        args = ["replace", out, archive, "--file", member]
    else:
        before = None
        args = ["add", archive, "--file", member, "--out", out]
    assert cli.main([*args, "--dry-run"]) == 0
    preview, = preview_rows(capsys)
    assert preview[:3] == (out, command, expected)
    assert (MANIFEST.read_bytes() if MANIFEST.exists() else None) == before
    assert cli.main(args) == 0
    assert manifest() == [{"out": out, "source": expected}]


@pytest.mark.parametrize("flags", [
    ["--file", "member"], ["--glob", "*"], ["--out", "other"], ["--out-dir", "other"],
    ["--checksum", "md5:" + "a" * 32],
])
def test_add_rejects_archive_or_remote_options_for_local_sources(flags, monkeypatch):
    monkeypatch.setattr(cli, "MetadataClient", forbidden)
    assert cli.main(["add", "local-file", *flags]) == 2
    assert not MANIFEST.exists()


@pytest.mark.parametrize("sources", [[URL], ["zenodo:1256592", URL], ["zenodo:1256592", "reads:SRR1"]])
@pytest.mark.parametrize("selector", ["--file", "--glob"])
def test_add_rejects_selectors_without_one_archive(sources, selector, monkeypatch):
    monkeypatch.setattr(cli, "MetadataClient", forbidden)
    assert cli.main(["add", *sources, selector, "data.txt"]) == 2
    assert not MANIFEST.exists()


@pytest.mark.parametrize("sources", [["zenodo:1256592"], [URL, f"{URL}.gz"], ["local-file", URL]])
def test_add_requires_one_direct_url_for_a_checksum(sources, monkeypatch):
    monkeypatch.setattr(cli, "MetadataClient", forbidden)
    assert cli.main(["add", *sources, "--checksum", "md5:" + "a" * 32]) == 2
    assert not MANIFEST.exists()


def test_multi_source_add_validates_all_placements_before_writing(monkeypatch):
    monkeypatch.setattr(cli, "MetadataClient", forbidden)
    second = "https://example.net/second.txt"
    assert cli.main(["add", URL, second, "--out", "both"]) == 2
    assert not MANIFEST.exists()
    assert cli.main(["add", URL, "https://example.net/input.txt"]) == 2
    assert not MANIFEST.exists()
    assert cli.main(["add", "local-file", URL, second]) == 0
    assert {entry["out"]: entry["source"] for entry in manifest()} == {
        "local-file": {"kind": "local"},
        "data/input.txt": source_url(),
        "data/second.txt": source_url(second),
    }


def test_replace_accepts_only_local_keyword_or_the_same_output_path():
    assert cli.main(["add", URL, "--out", "target"]) == 0
    before = MANIFEST.read_bytes()
    assert cli.main(["replace", "target", "other"]) == 2
    assert cli.main(["replace", "undeclared", URL]) == 2
    assert MANIFEST.read_bytes() == before
    for source in ("local", "target"):
        assert cli.main(["replace", "target", source]) == 0
        assert manifest() == [{"out": "target", "source": {"kind": "local"}}]
        assert cli.main(["replace", "target", URL]) == 0
        assert manifest() == [{"out": "target", "source": source_url()}]


@pytest.mark.parametrize("position", ["before", "after_command", "after_args"])
def test_project_option_pins_every_command(project, monkeypatch, capsys, zenodo, position):
    assert cli.main(["add", "parent-only"]) == 0
    parent_manifest = MANIFEST.read_bytes()
    target = project / "pinned"
    target.mkdir()
    caller = project / "caller"
    caller.mkdir()
    monkeypatch.chdir(caller)

    def run(command, *args):
        override = ["--project", "../pinned"]
        argv = {
            "before": [*override, command, *args],
            "after_command": [command, *override, *args],
            "after_args": [command, *args, *override],
        }[position]
        assert cli.main(argv) == 0
        return capsys.readouterr().out

    run("init")
    assert (target / MANIFEST).read_bytes() == b"version = 6\ninput = []\n"
    assert "zenodo:1256592" in run("search", "zenodo:1256592")
    assert run("add", URL, "--out", "child") == "out\nchild\n"
    assert run("replace", "child", "local") == "out\nchild\n"
    (target / "child").write_bytes(b"selected")
    assert "out\tsize_bytes\tsha256\nchild\t8\t" in run("sync", "child")
    assert "child\tok\t" in run("check", "child")
    assert (project / MANIFEST).read_bytes() == parent_manifest
    assert list(caller.iterdir()) == []


def test_search_validates_explicit_project_and_works_without_one(monkeypatch, capsys, zenodo):
    assert not MANIFEST.exists() and not LOCK.exists()
    assert cli.main(["search", "zenodo:1256592"]) == 0
    assert "zenodo:1256592" in capsys.readouterr().out
    monkeypatch.setattr(cli, "MetadataClient", forbidden)
    Path("regular-file").touch()
    for root in ("nonexistent", "regular-file"):
        assert cli.main(["search", "zenodo:1256592", "--project", root]) == 2
        assert root in capsys.readouterr().err


def test_project_option_does_not_split_variadic_operands(project, capsys):
    target = project / "pinned"
    target.mkdir()
    assert cli.main(["add", "first", "--project", "pinned", "second"]) == 0
    for out in ("first", "second"):
        (target / out).write_bytes(out.encode())
    assert cli.main(["sync", "second", "--project", "pinned", "first"]) == 0
    capsys.readouterr()
    assert cli.main(["check", "first", "--project", "pinned", "second"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "out\tstatus\tsha256", f"first\tok\t{digest(b'first')}", f"second\tok\t{digest(b'second')}",
    ]
    assert not MANIFEST.exists() and not LOCK.exists()


@pytest.mark.parametrize("args", [[], ["--dry-run"]])
def test_add_rejects_existing_file_directory_collisions_in_any_mode(args, capsys):
    Path("directory").mkdir()
    Path("file").touch()
    for out in ("directory", "file/nested"):
        assert cli.main(["add", *args, "valid", out]) == 2
        assert out in capsys.readouterr().err
        assert not MANIFEST.exists()
        assert not Path("valid").exists()


def test_add_validates_the_whole_batch_and_does_not_read_lock(monkeypatch, capsys):
    monkeypatch.setattr(cli, "MetadataClient", forbidden)
    LOCK.write_bytes(b"unreadable lock syntax")
    assert cli.main(["add", URL, "--out", "subset/file"]) == 0
    assert cli.main(["add", URL, "--out", "second"]) == 0
    original = MANIFEST.read_bytes()
    for outputs in (["ok", "subset"], ["ok", "subset/file"], ["ok", "ok"], ["ok", "../bad"]):
        assert cli.main(["add", *outputs]) == 2
        assert MANIFEST.read_bytes() == original
    assert manifest() == [{"out": out, "source": source_url()} for out in ("subset/file", "second")]
    assert LOCK.read_bytes() == b"unreadable lock syntax"
    error = capsys.readouterr().err
    assert "subset/file" in error and "duplicate destination" in error


def test_add_manifest_schema_error_stops_before_metadata(monkeypatch, capsys):
    before = b'version = 6\n[[input]]\nout = "a"\nsource = {kind = "local", checksum = "unknown"}\n'
    MANIFEST.write_bytes(before)
    monkeypatch.setattr(cli, "MetadataClient", forbidden)
    assert cli.main(["add", "reads:SRR1039508"]) == 2
    assert "unknown keys: checksum" in capsys.readouterr().err
    assert MANIFEST.read_bytes() == before
    assert not LOCK.exists()


def test_add_url_rejects_ncbi_redirect_paths_without_echoing_them(capsys):
    url = "https://locate.ncbi.nlm.nih.gov/sdlr/temporary-credential"
    assert cli.main(["add", url]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "shareable" in captured.err
    assert "temporary-credential" not in captured.err
    assert not MANIFEST.exists()


def test_sync_is_deterministic_offline_and_retains_previous_lock_on_failure(monkeypatch, capsys):
    monkeypatch.setattr(cli, "MetadataClient", forbidden)
    monkeypatch.setattr(operations, "MetadataClient", forbidden)
    monkeypatch.setattr(fetcher, "_retrieve", forbidden)
    assert cli.main(["add", URL, "--out", "z.txt"]) == 0
    assert cli.main(["add", "a.txt"]) == 0
    Path("z.txt").write_bytes(b"file placed by hand")
    Path("a.txt").write_bytes(b"")
    assert cli.main(["sync"]) == 0
    assert list(lock_records()) == ["a.txt", "z.txt"]
    assert lock_records()["a.txt"] == {"size_bytes": 0, "sha256": digest(b"")}
    assert lock_records()["z.txt"] == {"size_bytes": 19, "sha256": digest(b"file placed by hand")}
    assert capsys.readouterr().out.endswith(f"out\tsize_bytes\tsha256\na.txt\t0\t{digest(b'')}\nz.txt\t19\t{digest(b'file placed by hand')}\n")
    before = LOCK.read_bytes()
    header, *blocks = MANIFEST.read_text().split("[[input]]\n")
    MANIFEST.write_text(header + "".join("[[input]]\n" + block for block in reversed(blocks)))
    assert cli.main(["sync"]) == 0
    assert LOCK.read_bytes() == before
    Path("a.txt").unlink()
    assert cli.main(["sync"]) == 1
    assert "a.txt: Missing local input" in capsys.readouterr().err
    assert LOCK.read_bytes() == before


def test_selective_sync_rejects_collisions_with_carried_records_before_measurement(monkeypatch, capsys):
    assert cli.main(["add", "a"]) == 0
    Path("a").write_bytes(b"original")
    assert cli.main(["sync"]) == 0
    before = LOCK.read_bytes()
    MANIFEST.unlink()
    Path("a").unlink()
    assert cli.main(["add", "a/nested"]) == 0
    Path("a").mkdir()
    Path("a/nested").write_bytes(b"new")
    with monkeypatch.context() as patch:
        patch.setattr(fetcher, "_open_regular", forbidden)
        for flags in ([], ["--update"]):
            assert cli.main(["sync", *flags, "a/nested"]) == 2
            assert "destination path collision" in capsys.readouterr().err
            assert LOCK.read_bytes() == before
        assert cli.main(["sync", "--prune"]) == 0
    assert cli.main(["sync", "a/nested"]) == 0
    assert list(lock_records()) == ["a/nested"]


@pytest.mark.skipif(os.name == "nt", reason="creating symlinks on Windows may require elevated privileges")
@pytest.mark.parametrize("flags", [[], ["--locked"], ["--update"]])
def test_selective_sync_preflights_a_symlink_alias_to_a_carried_record(flags, monkeypatch, capsys):
    assert cli.main(["add", "original", "alias"]) == 0
    Path("original").write_bytes(b"data")
    Path("alias").write_bytes(b"data")
    assert cli.main(["sync"]) == 0
    before = LOCK.read_bytes()
    MANIFEST.write_text('version = 6\ninput = [{out = "alias", source = {kind = "local"}}]\n')
    Path("alias").unlink()
    Path("alias").symlink_to("original")
    monkeypatch.setattr(fetcher, "_open_regular", forbidden)
    assert cli.main(["sync", *flags, "alias"]) == 2
    error = capsys.readouterr().err
    assert "duplicate destination path" in error and "original" in error and "alias" in error
    assert LOCK.read_bytes() == before
    assert cli.main(["sync", "--prune"]) == 0
    assert set(lock_records()) == {"alias"}


def test_sync_prune_removes_all_undeclared_records_and_keeps_surviving_digests(monkeypatch, capsys):
    assert cli.main(["add", "a", "b", "c"]) == 0
    for out in ("a", "b", "c"):
        Path(out).write_bytes(out.encode())
    assert cli.main(["sync"]) == 0
    original = lock_records()
    MANIFEST.write_text(
        'version = 6\ninput = [{out = "a", source = {kind = "url", url = "https://example.org/input.txt"}}]\n'
    )
    Path("a").unlink()
    monkeypatch.setattr(cli, "MetadataClient", forbidden)
    monkeypatch.setattr(fetcher, "measure", forbidden)
    monkeypatch.setattr(models, "project_path", forbidden)
    capsys.readouterr()
    assert cli.main(["sync", "--prune"]) == 0
    assert capsys.readouterr().out == "out\nb\nc\n"
    assert lock_records() == {"a": original["a"]}
    assert Path("b").read_bytes() == b"b"
    assert Path("c").read_bytes() == b"c"
    assert cli.main(["check", "--manifest", "a"]) == 0
    assert capsys.readouterr().out == "out\tstatus\na\tlocked\n"


@pytest.mark.parametrize("has_lock", [False, True])
def test_sync_prune_no_op_leaves_metadata_untouched(has_lock, monkeypatch, capsys):
    assert cli.main(["add", "a"]) == 0
    if has_lock:
        Path("a").write_bytes(b"fixture")
        assert cli.main(["sync"]) == 0
        previous = b"   " + LOCK.read_bytes()
        LOCK.write_bytes(previous)
        original = LOCK.stat()
        Path("a").unlink()
    monkeypatch.setattr(operations, "commit", forbidden)
    monkeypatch.setattr(cli, "MetadataClient", forbidden)
    monkeypatch.setattr(fetcher, "measure", forbidden)
    capsys.readouterr()
    assert cli.main(["sync", "--prune"]) == 0
    assert capsys.readouterr().out == "out\n"
    if has_lock:
        assert LOCK.read_bytes() == previous
        assert (LOCK.stat().st_ino, LOCK.stat().st_mtime_ns) == (original.st_ino, original.st_mtime_ns)
    else:
        assert not LOCK.exists()


@pytest.mark.parametrize("flags", [[], ["--locked"], ["--update"]])
def test_sync_validates_output_before_parsing_lock(flags, monkeypatch, capsys):
    assert cli.main(["add", "a"]) == 0
    LOCK.write_bytes(b"lock syntax invalid on purpose")
    monkeypatch.setattr(models, "loads_lock", forbidden)
    monkeypatch.setattr(fetcher, "sync", forbidden)
    assert cli.main(["sync", *flags, "a", "b"]) == 2
    assert "unknown output path: 'b'" in capsys.readouterr().err
    assert LOCK.read_bytes() == b"lock syntax invalid on purpose"


def test_manifest_check_distinguishes_a_missing_lock_from_an_empty_lock(monkeypatch, capsys):
    assert cli.main(["init"]) == 0
    monkeypatch.setattr(cli, "MetadataClient", forbidden)
    monkeypatch.setattr(fetcher, "measure", forbidden)
    monkeypatch.setattr(fetcher, "check", forbidden)
    assert cli.main(["check"]) == 2
    assert capsys.readouterr().out == ""
    assert cli.main(["check", "--manifest"]) == 1
    assert capsys.readouterr().out == "out\tstatus\n"
    assert not LOCK.exists()
    LOCK.write_text(models.serialize_lock({}))
    assert cli.main(["check", "--manifest"]) == 0
    assert capsys.readouterr().out == "out\tstatus\n"


def test_manifest_check_selects_the_union_and_never_opens_data(monkeypatch, capsys):
    assert cli.main(["add", "kept", "removed"]) == 0
    for out in ("kept", "removed"):
        Path(out).write_bytes(out.encode())
    assert cli.main(["sync"]) == 0
    MANIFEST.write_text(
        'version = 6\ninput = [{out = "kept", source = {kind = "local"}}, '
        '{out = "unlocked", source = {kind = "local"}}]\n',
    )
    capsys.readouterr()
    assert cli.main(["check", "removed"]) == 0
    assert capsys.readouterr().out.startswith("out\tstatus\tsha256\nremoved\tok\t")
    assert cli.main(["check", "unlocked"]) == 2
    capsys.readouterr()

    monkeypatch.setattr(fetcher, "_open_regular", forbidden)
    monkeypatch.setattr(fetcher, "check", forbidden)
    monkeypatch.setattr(operations, "MetadataClient", forbidden)
    assert cli.main(["check", "--manifest"]) == 1
    assert capsys.readouterr().out == "out\tstatus\nkept\tlocked\nremoved\tremoved\nunlocked\tunlocked\n"
    for out in ("removed", "unlocked"):
        assert cli.main(["check", "--manifest", out]) == 1
        assert capsys.readouterr().out == f"out\tstatus\n{out}\t{out}\n"
    assert cli.main(["check", "--manifest", "kept"]) == 0
    assert capsys.readouterr().out == "out\tstatus\nkept\tlocked\n"
    assert cli.main(["check", "--manifest", "unknown"]) == 2


@pytest.mark.parametrize("flags", [[], ["--update"]])
def test_sync_creates_missing_lock_even_for_empty_manifest(flags):
    assert cli.main(["init"]) == 0
    assert cli.main(["sync", *flags]) == 0
    assert LOCK.read_text() == models.serialize_lock({})


def test_sync_locked_preflights_full_scope_and_reports_all_unmatched_paths(monkeypatch, capsys):
    for out in ("A", "B"):
        assert cli.main(["add", URL, "--out", out]) == 0
        Path(out).write_bytes(out.encode())
    assert cli.main(["sync"]) == 0
    old_lock = LOCK.read_bytes()
    MANIFEST.write_text('''version = 6
[[input]]
out = "A"
source = {kind = "url", url = "https://example.org/changed", checksum = "md5:00000000000000000000000000000000"}
[[input]]
out = "C"
source = {kind = "local"}
''')
    monkeypatch.setattr(fetcher, "sync", forbidden)
    assert cli.main(["sync", "--locked"]) == 1
    error = capsys.readouterr().err
    assert "A:" not in error
    assert "B: removed from mona.toml" in error
    assert "C: no locked digest" in error
    assert LOCK.read_bytes() == old_lock


@pytest.mark.parametrize("outputs", [[], ["file"]])
def test_sync_locked_requires_a_lock_file(outputs, monkeypatch, capsys):
    assert cli.main(["add", URL, "--out", "file"]) == 0
    monkeypatch.setattr(cli, "MetadataClient", forbidden)
    monkeypatch.setattr(fetcher, "sync", forbidden)
    assert cli.main(["sync", "--locked", *outputs]) == 2
    assert "missing mona.lock" in capsys.readouterr().err


def test_check_is_offline_in_a_lock_only_project(project, monkeypatch, capsys):
    assert cli.main(["add", "good", "bad", "gone", "directory"]) == 0
    for out in ("good", "bad", "gone", "directory"):
        Path(out).write_bytes(b"before")
    assert cli.main(["sync"]) == 0
    lock_bytes = LOCK.read_bytes()
    MANIFEST.unlink()
    Path("bad").write_bytes(b"after")
    Path("gone").unlink()
    Path("directory").unlink()
    Path("directory").mkdir()
    nested = Path("nested")
    nested.mkdir()
    monkeypatch.chdir(nested)
    monkeypatch.setattr(operations, "commit", forbidden)
    monkeypatch.setattr(cli, "MetadataClient", forbidden)
    monkeypatch.setattr(models, "loads_manifest", forbidden)
    capsys.readouterr()
    assert cli.main(["check"]) == 1
    statuses = (("bad", "mismatch"), ("directory", "unreadable"), ("gone", "missing"), ("good", "ok"))
    assert capsys.readouterr().out == "out\tstatus\tsha256\n" + "".join(
        f"{out}\t{status}\t{digest(b'before')}\n" for out, status in statuses
    )
    measure = fetcher._measure_final
    calls = []

    def measured(root, final, **kwargs):
        assert final == project / "good"
        calls.append(final)
        return measure(root, final, **kwargs)

    monkeypatch.setattr(fetcher, "_measure_final", measured)
    assert cli.main(["check", "good", "good"]) == 0
    assert calls == [project / "good"]
    assert capsys.readouterr().out == f"out\tstatus\tsha256\ngood\tok\t{digest(b'before')}\n"
    assert (project / LOCK).read_bytes() == lock_bytes
    assert not (project / MANIFEST).exists()


def test_check_does_not_use_parent_lock_for_nested_project(monkeypatch, capsys):
    assert cli.main(["init"]) == 0
    assert cli.main(["sync"]) == 0
    nested = Path("nested")
    nested.mkdir()
    monkeypatch.chdir(nested)
    MANIFEST.write_bytes(b"intentionally malformed and unread by check")
    monkeypatch.setattr(fetcher, "check", forbidden)
    assert cli.main(["check"]) == 2
    assert "missing mona.lock" in capsys.readouterr().err


@pytest.mark.parametrize(("original", "message"), [
    (b"invalid JSON", "invalid mona.lock JSON"),
    (b'{"lock_version": 5, "files": {}}', "format 5 is unsupported"),
    (json.dumps({"lock_version": 6, "files": {"file": {
        "source": {"kind": "local"}, "size_bytes": 0, "sha256": digest(b""),
    }}}).encode(), "unknown keys: source"),
])
def test_invalid_lock_fails_before_transfer_or_file_check(original, message, monkeypatch, capsys):
    assert cli.main(["add", "file"]) == 0
    LOCK.write_bytes(original)
    with monkeypatch.context() as patch:
        for method in ("sync", "check", "_open_regular"):
            patch.setattr(fetcher, method, forbidden)
        for command in (
            ["sync"], ["sync", "--locked", "file"], ["sync", "--update"], ["sync", "--prune"],
            ["check"], ["check", "--manifest"],
        ):
            assert cli.main(command) == 2
            error = capsys.readouterr().err
            assert "mona.lock" in error and message in error
            assert LOCK.read_bytes() == original


@pytest.mark.parametrize("flags", [[], ["--dry-run"]])
def test_external_edit_while_expanding_is_preserved(flags, monkeypatch, capsys):
    assert cli.main(["init"]) == 0
    edited = MANIFEST.read_bytes() + b"# edit in another process\n"
    expand = cli.planner.expand_source

    def edit(*args, **kwargs):
        MANIFEST.write_bytes(edited)
        return expand(*args, **kwargs)

    monkeypatch.setattr(cli.planner, "expand_source", edit)
    assert cli.main(["add", *flags, "file"]) == 1
    assert "project files changed" in capsys.readouterr().err
    assert MANIFEST.read_bytes() == edited
    assert list(Path.cwd().iterdir()) == [Path.cwd() / MANIFEST]


def test_failed_lock_replacement_retains_previous_records(monkeypatch, capsys):
    assert cli.main(["add", "file"]) == 0
    Path("file").write_bytes(b"original")
    assert cli.main(["sync"]) == 0
    before = LOCK.read_bytes()
    Path("file").write_bytes(b"new bytes")

    def fail(staged, final, *, src_dir_fd):
        assert final.name == "mona.lock"
        raise OSError("disk error")

    monkeypatch.setattr(os, "replace", fail)
    assert cli.main(["sync", "--update"]) == 1
    assert "disk error" in capsys.readouterr().err
    assert LOCK.read_bytes() == before
    assert sorted(path.name for path in Path.cwd().iterdir()) == ["file", "mona.lock", "mona.toml"]


@pytest.mark.skipif(os.name == "nt", reason="advisory directory lock is Unix-only")
def test_concurrent_additions_are_retained():
    statuses = []
    start = threading.Barrier(2)

    def declare(name):
        start.wait(timeout=10)
        statuses.append(cli.main(["add", name]))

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


@pytest.mark.parametrize("flags", [[], ["--locked"], ["--update"]])
@pytest.mark.parametrize("value", ["abc", "1.5", "0", "-1"])
def test_invalid_positive_integer(flags, value, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["sync", *flags, "--jobs", value])
    assert exc.value.code == 2
    assert "argument --jobs: expected a positive integer" in capsys.readouterr().err


@pytest.mark.parametrize("args", [
    ["add"], ["add", URL, "--out", "a", "--out-dir", "b"], ["add", "file", "--replace"],
    ["check", "--jobs", "2"], ["check", "--source"], ["replace", "file"],
    ["sync", "--locked", "--update"], ["sync", "--update", "--prune"], ["sync", "--locked", "--prune"],
    ["sync", "--prune", "file"], ["sync", "file", "--prune"], ["sync", "--prune", "--jobs", "2"],
    ["fetch"], ["lock"], ["restore"], ["status"],
])
def test_invalid_usage(args):
    try:
        assert cli.main(args) == 2
    except SystemExit as exc:
        assert exc.code == 2


def test_interrupted_search_returns_130(monkeypatch):
    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "MetadataClient", interrupt)
    assert cli.main(["search", "gencode:46"]) == 130


def test_interrupted_parallel_sync_returns_130_preserving_lock_and_clearing_staging(monkeypatch):
    assert cli.main(["add", "existing"]) == 0
    Path("existing").write_bytes(b"file")
    assert cli.main(["sync"]) == 0
    original = LOCK.read_bytes()
    urls = ("https://example.org/interrupted", "https://example.org/pending")
    assert cli.main(["add", *urls]) == 0
    start = threading.Barrier(2, timeout=5)

    def interrupt(url, receive, reset, *, stop, retry):
        receive(b"partial content")
        start.wait()
        if url == urls[0]:
            raise KeyboardInterrupt
        assert stop.wait(5)

    monkeypatch.setattr(fetcher, "_http", interrupt)
    assert cli.main(["sync", "--jobs", "2"]) == 130
    assert LOCK.read_bytes() == original
    assert sorted(path.name for path in Path.cwd().iterdir()) == ["existing", "mona.lock", "mona.toml"]
