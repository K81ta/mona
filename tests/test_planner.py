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


def test_placement_only_relocates_reference_and_reads_without_resolving():
    manifest = {"version": 3, "reference": {"ref": {}}, "reads": {"reads": {"accession": "ERR1"}}}
    resolve = Resolver()
    before = plan(manifest, None, resolve)
    resolve.calls.clear()
    manifest["directory"] = "artifacts"
    manifest["reads"]["reads"]["out_dir"] = "fastq/rnaseq"
    after = plan(manifest, before, resolve)
    assert resolve.calls == []
    assert files(before, "reads")[0]["path"] == "data/reads/ERR1/nested/a"
    assert files(after, "reads")[0]["path"] == "fastq/rnaseq/ERR1/nested/a"
    assert files(after, "ref")[0]["path"] == "artifacts/ref/genome/a"
    assert files(after, "reads")[0]["checksum"] == MD5
    assert files(after, "ref")[0]["checksum"] == MD5
    manifest["reference"]["ref"]["out"] = "renamed.fasta"
    result = plan(manifest, after, resolve)
    assert files(result, "ref")[0]["path"] == "renamed.fasta"
    assert files(result, "ref")[0]["member"] == "genome/a"
    assert resolve.calls == []


def test_reconcile_resolves_new_and_changed_selection_only_and_lists_stale_differences():
    manifest = {"version": 3, "reference": {key: {} for key in ("refresh", "change", "remove", "switch", "same")}}
    resolve = Resolver()
    before = plan(manifest, None, resolve)
    resolve.calls.clear()
    spec = manifest["reference"]
    del spec["remove"], spec["switch"]
    spec["change"]["assembly"] = "GCF_000000002.1"
    spec["new"] = {}
    manifest["reads"] = {"switch": {"accession": "ERR1", "format": "sra"}}
    manifest["directory"] = "out"
    assert lock_differences(manifest, before) == [
        "directory: 'data' -> 'out'",
        "change: assembly: (unset) -> 'GCF_000000002.1'",
        "new: missing from mona.lock",
        "remove: no longer declared in mona.toml",
        "switch: category: reference -> reads",
        "switch: accession: (unset) -> 'ERR1'",
        "switch: format: (unset) -> 'sra'",
    ]
    after = plan(manifest, before, resolve, refresh={"refresh"})
    assert [(category, name) for category, name, _ in resolve.calls] == [
        ("reference", "change"), ("reference", "new"), ("reference", "refresh"), ("reads", "switch"),
    ]
    assert set(after["datasets"]) == {"change", "new", "refresh", "same", "switch"}
    assert locked_matches(manifest, after)
    assert not locked_matches(manifest, None)


def test_invalid_refresh_and_known_collision_fail_before_any_resolution():
    resolve = Resolver()
    with pytest.raises(SpecError, match="unknown dataset"):
        plan({"version": 3, "reference": {"ok": {}}}, None, resolve, refresh=["missing"])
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
    moved = plan(manifest, after, resolve, project=tmp_path)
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
    assert files(after, "direct") == [{"path": "data/direct/reads etc.gz", "size_bytes": 0, "checksum": MD5}]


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
