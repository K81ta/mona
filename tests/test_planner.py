from copy import deepcopy
import hashlib
import tomllib

import pytest

from mona.models import SpecError, dump_lock
from mona.planner import lock_differences, locked_matches, plan, summarize


MD5 = "md5:" + "1" * 32
SHA = "sha256:" + "2" * 64


class Resolver:
    def __init__(self, project=None):
        self.calls = []
        self.results = {}
        self.project = project

    def __call__(self, category, name, spec):
        self.calls.append((category, name, spec))
        if name in self.results:
            return deepcopy(self.results[name])
        if category == "reference":
            return {
                "resolved": {
                    "provider": spec.get("provider", "ncbi_refseq"),
                    "assembly": spec.get("assembly", "GCF_000000001.1"),
                    "release": spec.get("release", "1"),
                },
                "files": [
                    {"member": "genome/a", "url": "https://example.org/a", "size_bytes": 0, "checksum": MD5},
                ],
            }
        if category == "reads":
            return {
                "files": [
                    {"run": "ERR1", "archive": "ena", "member": "nested/a", "url": "https://example.org/a",
                     "size_bytes": 4, "checksum": MD5},
                ],
            }
        if category == "url":
            return {"files": [{}]}
        path = spec["path"]
        content = (self.project / path).read_bytes()
        return {"files": [{"path": path, "size_bytes": len(content),
                           "checksum": "sha256:" + hashlib.sha256(content).hexdigest()}]}


def files(lock, name):
    return lock["datasets"][name]["files"]


def test_normalized_equality_ignores_comments_defaults_order_and_repeat_patterns():
    before = tomllib.loads("""
version=3
[reads.seq]
accession='ERP1'
[reference.ref]
release='116'
files=['genome/*','*a','genome/*']
""")
    after = tomllib.loads("""
directory='data'
version=3
[reference.ref]
# Retain the same set of selected files.
files=['*a','genome/*']
release='116'
[reads.seq]
format='ena_fastq'
accession='ERP1'
""")
    resolve = Resolver()
    lock = plan(before, None, resolve)
    assert locked_matches(after, lock)
    assert lock["datasets"]["ref"]["spec"]["files"] == ["*a", "genome/*"]
    resolve.calls.clear()
    assert plan(after, lock, resolve) == lock
    assert resolve.calls == []


def test_explicit_placement_changes_require_refresh_and_resolve_again():
    manifest = {"version": 3, "reference": {"ref": {}}, "reads": {"reads": {"accession": "ERR1"}}}
    resolve = Resolver()
    before = plan(manifest, None, resolve)
    resolve.calls.clear()
    manifest["reference"]["ref"]["out"] = "renamed.fasta"
    manifest["reads"]["reads"]["out_dir"] = "fastq/rnaseq"
    with pytest.raises(SpecError) as exc:
        plan(manifest, before, resolve)
    assert "reads: out_dir: (unset) -> 'fastq/rnaseq'" in str(exc.value)
    assert "ref: out: (unset) -> 'renamed.fasta'" in str(exc.value)
    assert "mona lock --refresh reads --refresh ref" in str(exc.value)
    assert resolve.calls == []
    after = plan(manifest, before, resolve, refresh=["reads", "ref", "reads"])
    assert resolve.calls == [("reads", "reads", {"accession": "ERR1", "format": "ena_fastq"}),
                             ("reference", "ref", {})]
    assert files(before, "reads")[0]["path"] == "data/reads/ERR1/nested/a"
    assert files(after, "reads")[0]["path"] == "fastq/rnaseq/ERR1/nested/a"
    assert files(after, "reads")[0]["checksum"] == MD5
    assert files(after, "ref")[0]["checksum"] == MD5
    assert files(after, "ref")[0]["path"] == "renamed.fasta"
    assert files(after, "ref")[0]["member"] == "genome/a"


def test_plain_lock_preflights_every_changed_field_and_resolves_only_additions():
    manifest = {"version": 3, "reference": {key: {} for key in ("refresh", "change", "remove", "switch", "same")}}
    resolve = Resolver()
    before = plan(manifest, None, resolve)
    resolve.calls.clear()
    spec = manifest["reference"]
    del spec["remove"], spec["switch"]
    spec["change"]["assembly"] = "GCF_000000002.1"
    spec["new"] = {}
    manifest["reads"] = {"switch": {"accession": "ERR1", "format": "sra"}}
    assert lock_differences(manifest, before) == [
        "change: assembly: (unset) -> 'GCF_000000002.1'",
        "new: missing from mona.lock",
        "remove: no longer declared in mona.toml",
        "switch: category: reference -> reads",
        "switch: accession: (unset) -> 'ERR1'",
        "switch: format: (unset) -> 'sra'",
    ]
    original = dump_lock(before)
    with pytest.raises(SpecError) as exc:
        plan(manifest, before, resolve)
    message = str(exc.value)
    assert "change: assembly: (unset) -> 'GCF_000000002.1'" in message
    assert "switch: category: reference -> reads" in message
    assert "switch: accession: (unset) -> 'ERR1'" in message
    assert "switch: format: (unset) -> 'sra'" in message
    assert "mona lock --refresh change --refresh switch" in message
    assert resolve.calls == []
    assert dump_lock(before) == original

    after = plan(manifest, before, resolve, refresh={"refresh", "switch"})
    assert [(category, name) for category, name, _ in resolve.calls] == [
        ("reference", "refresh"), ("reads", "switch"),
    ]
    assert set(after["datasets"]) == {"change", "remove", "refresh", "same", "switch"}
    assert after["datasets"]["switch"]["category"] == "reads"
    for name in ("change", "remove", "same"):
        assert after["datasets"][name] == before["datasets"][name]
    assert not locked_matches(manifest, after)
    assert not locked_matches(manifest, None)
    resolve.calls.clear()
    changed = plan(manifest, after, resolve, refresh=["change"])
    assert resolve.calls == [("reference", "change", {"assembly": "GCF_000000002.1"})]
    resolve.calls.clear()
    final = plan(manifest, changed, resolve)
    assert resolve.calls == [("reference", "new", {})]
    assert set(final["datasets"]) == {"change", "new", "refresh", "same", "switch"}
    for name in ("change", "refresh", "same", "switch"):
        assert final["datasets"][name] == changed["datasets"][name]
    assert locked_matches(manifest, final)
    assert dump_lock(before) == original


def test_directory_change_preserves_unselected_paths_and_requires_explicit_group():
    manifest = {"version": 3, "reference": {"a": {}, "b": {}, "explicit": {"out": "fixed.fa"}}}
    resolve = Resolver()
    initial = plan(manifest, None, resolve)
    manifest["directory"] = "artifacts"
    resolve.calls.clear()
    with pytest.raises(SpecError) as exc:
        plan(manifest, initial, resolve)
    assert "a: directory: 'data' -> 'artifacts'" in str(exc.value)
    assert "b: directory: 'data' -> 'artifacts'" in str(exc.value)
    assert "mona lock --refresh a --refresh b" in str(exc.value)
    with pytest.raises(SpecError, match="mona lock --refresh a --refresh b"):
        plan(manifest, initial, resolve, refresh="a")
    assert resolve.calls == []

    still_old = plan(manifest, initial, resolve, refresh="explicit")
    assert still_old == initial
    assert resolve.calls == [("reference", "explicit", {})]
    resolve.calls.clear()
    migrated = plan(manifest, still_old, resolve, refresh=["b", "a"])
    assert resolve.calls == [("reference", "a", {}), ("reference", "b", {})]
    assert migrated["directory"] == "artifacts"
    assert files(migrated, "a")[0]["path"] == "artifacts/a/genome/a"
    assert files(migrated, "b")[0]["path"] == "artifacts/b/genome/a"
    assert migrated["datasets"]["explicit"] == initial["datasets"]["explicit"]
    assert locked_matches(manifest, migrated)


def test_directory_change_with_no_retained_default_paths_needs_no_refresh():
    resolve = Resolver()
    manifest = {"version": 3, "reference": {"a": {}, "explicit": {"out": "fixed.fa"}}}
    initial = plan(manifest, None, resolve)
    resolve.calls.clear()
    after = plan({"version": 3, "directory": "artifacts", "reference": {"explicit": {"out": "fixed.fa"}}},
                 initial, resolve)
    assert resolve.calls == []
    assert after["directory"] == "artifacts"
    assert after["datasets"] == {"explicit": initial["datasets"]["explicit"]}


def test_directory_change_reports_pending_default_path_removal():
    resolve = Resolver()
    initial = plan({"version": 3, "reference": {"keep": {}, "remove": {}}}, None, resolve)
    manifest = {"version": 3, "directory": "artifacts", "reference": {"keep": {}}}
    resolve.calls.clear()
    with pytest.raises(SpecError) as exc:
        plan(manifest, initial, resolve, refresh="keep")
    assert "default-placed locked inputs: remove" in str(exc.value)
    assert "Temporarily restore directory to 'data'" in str(exc.value)
    assert "mona lock --refresh keep" in str(exc.value)
    assert resolve.calls == []
    removed = plan(dict(manifest, directory="data"), initial, resolve)
    after = plan(manifest, removed, resolve, refresh="keep")
    assert resolve.calls == [("reference", "keep", {})]
    assert files(after, "keep")[0]["path"] == "artifacts/keep/genome/a"


def test_refresh_uses_locked_placements_for_unselected_and_ignores_pending_collisions():
    resolve = Resolver()
    initial = plan({"version": 3, "url": {
        "remove": {"url": "https://example.org/old", "out": "removed.txt"},
        "change": {"url": "https://example.org/other", "out": "other.txt"},
        "selected": {"url": "https://example.org/old", "out": "old.txt"},
    }}, None, resolve)
    resolve.calls.clear()
    manifest = {"version": 3, "url": {
        "change": {"url": "https://example.org/other", "out": "new.txt"},
        "register": {"url": "https://example.org/new", "out": "new.txt"},
        "selected": {"url": "https://example.org/new", "out": "new.txt"},
    }}
    after = plan(manifest, initial, resolve, refresh="selected")
    assert resolve.calls == [("url", "selected", {"url": "https://example.org/new"})]
    assert files(after, "selected")[0]["path"] == "new.txt"
    assert "register" not in after["datasets"]
    for name in ("change", "remove"):
        assert initial["datasets"][name] == after["datasets"][name]
    resolve.calls.clear()
    original = dump_lock(after)
    for path, name in (("removed.txt", "remove"), ("other.txt", "change")):
        manifest["url"]["selected"]["out"] = path
        with pytest.raises(SpecError, match=f"duplicate destination path: {name}.*selected"):
            plan(manifest, after, resolve, refresh="selected")
    assert resolve.calls == []
    assert dump_lock(after) == original


def test_refresh_validates_new_archive_members_against_preserved_locked_files():
    resolve = Resolver()
    resolve.results["retained"] = {"resolved": {"provider": "ncbi_refseq"}, "files": [{"member": "same"}]}
    manifest = {"version": 3, "reference": {"selected": {"out_dir": "shared"}, "retained": {"out_dir": "shared"}}}
    initial = plan(manifest, None, resolve)
    previous = dump_lock(initial)
    del manifest["reference"]["retained"]
    resolve.results["selected"] = resolve.results["retained"]
    resolve.calls.clear()
    with pytest.raises(SpecError, match="duplicate destination path: retained.*selected"):
        plan(manifest, initial, resolve, refresh="selected")
    assert resolve.calls == [("reference", "selected", {})]
    assert dump_lock(initial) == previous


def test_existing_archive_member_conflict_fails_before_resolving_an_addition():
    resolve = Resolver()
    manifest = {"version": 3, "reference": {"retained": {"out_dir": "shared"}}}
    initial = plan(manifest, None, resolve)
    manifest["url"] = {"new": {"url": "https://example.org/new", "out": "shared/genome/a"}}
    resolve.calls.clear()
    with pytest.raises(SpecError, match="duplicate destination"):
        plan(manifest, initial, resolve)
    assert resolve.calls == []


def test_invalid_refresh_and_known_collision_fail_before_any_resolution():
    resolve = Resolver()
    initial = plan({"version": 3, "reference": {"locked": {}, "remove": {}}}, None, resolve)
    resolve.calls.clear()
    with pytest.raises(SpecError, match="unknown dataset"):
        plan({"version": 3, "reference": {"ok": {}}}, None, resolve, refresh=["missing"])
    with pytest.raises(SpecError, match="new: missing from mona.lock"):
        plan({"version": 3, "reference": {"locked": {}, "new": {}}}, initial, resolve,
             refresh=["locked", "new"])
    with pytest.raises(SpecError, match="remove: no longer declared in mona.toml"):
        plan({"version": 3, "reference": {"locked": {}}}, initial, resolve, refresh=["locked", "remove"])
    with pytest.raises(SpecError, match="duplicate destination"):
        plan({"version": 3, "reference": {"ok": {"out": "file"}}, "local": {"input": {"path": "file"}}},
             None, resolve)
    assert resolve.calls == []


def test_out_requires_one_file_on_refresh_and_preserves_previous_lock():
    manifest = {"version": 3, "reference": {"ref": {"out": "ref.fa"}}}
    resolve = Resolver()
    before = plan(manifest, None, resolve)
    serialized = dump_lock(before)
    resolve.results["ref"] = {"resolved": {"provider": "ncbi_refseq"}, "files": [
        {"member": "a"}, {"member": "b"},
    ]}
    with pytest.raises(SpecError, match="selection has 2"):
        plan(manifest, before, resolve, refresh=["ref"])
    assert dump_lock(before) == serialized


def test_refresh_matches_reads_identity_not_positions_urls_or_project_paths():
    manifest = {"version": 3, "reads": {"seq": {"accession": "GSE1"}}}
    resolve = Resolver()
    resolve.results["seq"] = {"files": [
        {"run": "ERR1", "archive": "ena", "member": "a", "size_bytes": 2},
        {"run": "ERR1", "archive": "ena", "member": "b"},
        {"run": "ERR2", "archive": "ena", "member": "c", "bsd_sum": [7, 1]},
        {"run": "ERR3", "archive": "ena", "member": "a"},
        {"run": "ERR5", "archive": "ena", "member": "a", "url": "https://example.org/old"},
        {"run": "ERR6", "archive": "ena", "member": "b"},
        {"run": "ERR7", "archive": "ena", "member": "b"},
    ]}
    before = plan(manifest, None, resolve)
    for file in files(before, "seq"):
        file["checksum"] = SHA
    resolve.results["seq"] = {"files": [
        {"run": "ERR7", "archive": "ena", "member": "b", "size_bytes": 9},
        {"run": "ERR6", "archive": "ena", "member": "b", "checksum": MD5},
        {"run": "ERR5", "archive": "ena", "member": "a", "url": "https://example.org/new"},
        {"run": "ERR4", "archive": "ena", "member": "a"},
        {"run": "ERR3", "archive": "ncbi", "member": "a"},
        {"run": "ERR2", "archive": "ena", "member": "c", "bsd_sum": [8, 1]},
        {"run": "ERR1", "archive": "ena", "member": "a", "size_bytes": 3},
    ]}
    manifest["reads"]["seq"]["out_dir"] = "new"
    messages = []
    after = plan(manifest, before, resolve, refresh="seq", report=messages.append)
    assert [record.get("checksum") for record in files(after, "seq")] == [
        None, None, None, None, SHA, MD5, SHA,
    ]
    assert files(after, "seq")[4]["path"] == "new/ERR5/a"
    assert files(after, "seq")[4]["url"] == "https://example.org/new"
    assert all(file["checksum"] == SHA for file in files(before, "seq"))
    for changed in ("removed archive member", "added archive member", "size_bytes", "bsd_sum", "checksum"):
        assert any(changed in message for message in messages)


def test_reference_identity_includes_distribution_and_release():
    manifest = {"version": 3, "reference": {"ref": {}}}
    resolver = Resolver()
    resolver.results["ref"] = {
        "resolved": {"provider": "ensembl", "release": "116", "distribution": "https://example.org/release116"},
        "files": [{"member": "a.gz", "size_bytes": 20}],
    }
    start = plan(manifest, None, resolver)
    files(start, "ref")[0]["checksum"] = SHA
    assert plan(manifest, start, resolver, refresh=["ref"]) == start
    for field, changed in (("release", "117"), ("distribution", "https://example.org/other")):
        original = resolver.results["ref"]["resolved"][field]
        resolver.results["ref"]["resolved"][field] = changed
        refreshed = plan(manifest, start, resolver, refresh=["ref"])
        assert "checksum" not in files(refreshed, "ref")[0]
        resolver.results["ref"]["resolved"][field] = original


def test_refresh_local_rehashes_but_unchanged_declaration_does_not(tmp_path):
    file = tmp_path / "input"
    other = tmp_path / "other"
    file.write_bytes(b"before")
    other.write_bytes(b"other")
    manifest = {"version": 3, "local": {"reads": {"path": "input"}}}
    resolve = Resolver(tmp_path)
    before = plan(manifest, None, resolve, project=tmp_path)
    resolve.calls.clear()
    file.write_bytes(b"changed")
    assert plan(manifest, before, resolve, project=tmp_path) == before
    assert resolve.calls == []
    after = plan(manifest, before, resolve, refresh=["reads"], project=tmp_path)
    assert files(after, "reads")[0]["checksum"] != files(before, "reads")[0]["checksum"]
    manifest["local"]["reads"]["path"] = "other"
    resolve.calls.clear()
    with pytest.raises(SpecError, match="mona lock --refresh reads"):
        plan(manifest, after, resolve, project=tmp_path)
    assert resolve.calls == []
    moved = plan(manifest, after, resolve, refresh=["reads"], project=tmp_path)
    assert files(moved, "reads")[0]["path"] == "other"
    assert files(moved, "reads")[0]["checksum"] != files(after, "reads")[0]["checksum"]
    assert file.read_bytes() == b"changed"


def test_refresh_direct_adopts_published_metadata_or_clears_previous_pin():
    manifest = {"version": 3, "url": {"direct": {"url": "https://example.org/reads%20etc.gz"}}}
    resolve = Resolver()
    before = plan(manifest, None, resolve)
    assert files(before, "direct")[0]["path"] == "data/direct/reads etc.gz"
    files(before, "direct")[0]["checksum"] = SHA
    resolve.calls.clear()
    assert plan(manifest, before, resolve) == before
    assert resolve.calls == []
    assert "checksum" not in files(plan(manifest, before, resolve, refresh=["direct"]), "direct")[0]
    resolve.results["direct"] = {"files": [{"size_bytes": 0, "checksum": MD5}]}
    after = plan(manifest, before, resolve, refresh=["direct"])
    assert files(after, "direct") == [{"path": "data/direct/reads etc.gz", "size_bytes": 0, "checksum": MD5,
                                       "checksum_source": "provider-published"}]


def test_summary_uses_locked_rows_and_distinguishes_zero_unknown_and_runs():
    manifest = {"version": 3, "url": {"targets": {"url": "https://example.org/", "out": "targets.gz"}},
                "reads": {"seq": {"accession": "GSE1", "out_dir": "reads"}}}
    resolve = Resolver()
    resolve.results["seq"] = {"files": [
        {"run": "ERR1", "archive": "ena", "member": "a", "size_bytes": 0, "checksum": MD5},
        {"run": "ERR1", "archive": "ena", "member": "b", "size_bytes": 3},
        {"run": "ERR2", "archive": "ena", "member": "a"},
    ]}
    lock = plan(manifest, None, resolve)
    resolve.calls.clear()
    assert summarize(lock) == [
        {"name": "seq", "runs": 2, "files": 3, "known_bytes": 3, "unknown_size_files": 1,
         "unpinned_files": 2, "destination": "reads"},
        {"name": "targets", "runs": "", "files": 1, "known_bytes": 0, "unknown_size_files": 1,
         "unpinned_files": 1, "destination": "targets.gz"},
    ]
    assert summarize(lock, only="targets")[0]["name"] == "targets"
    assert not resolve.calls
