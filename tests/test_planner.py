import tomllib

import pytest

from mona.models import SpecError
from mona.planner import locked_matches, plan


class Resolver:
    def __init__(self):
        self.calls = []

    def __call__(self, category, name, spec):
        self.calls.append((category, name))
        provider = spec.get("provider", "ncbi_refseq") if category == "reference" else "ena"
        run = {"run": "ERR1"} if category == "reads" else {}
        parent = f"{name}/ERR1" if run else name
        return {
            **{k: v for k, v in spec.items() if k not in {"file", "files", "extract"}},
            "category": category, "name": name, "provider": provider, "spec": spec,
            "files": [{
                **run, "filename": "a", "path": f"{parent}/a", "url": "https://example.org/a",
                "size_bytes": len(self.calls), "extract": False,
            }],
        }


def test_normalized_equality_ignores_comments_defaults_and_table_order():
    before = tomllib.loads("""
version=1
[reads.seq]
accession='ERP1'
format='sra'
[reference.ref]
release='116'
""")
    after = tomllib.loads("""
directory='data'
version=1
[reference.ref]
extract=false # explicit default
release='116'
[reads.seq]
format='sra'
extract=false
accession='ERP1'
""")
    resolve = Resolver()
    lock = plan(before, None, resolve)
    assert locked_matches(after, lock)
    resolve.calls.clear()
    assert plan(after, lock, resolve) == lock
    assert resolve.calls == []


def test_update_refresh_remove_relocate_and_change_category():
    manifest = {"version": 1, "reference": {key: {} for key in ("fresh", "change", "rm", "move", "same")}}
    resolve = Resolver()
    before = plan(manifest, None, resolve)
    resolve.calls.clear()
    spec = manifest["reference"]
    del spec["rm"], spec["move"]
    spec["change"]["assembly"] = "GCF_1.1"
    manifest["reads"] = {"move": {"accession": "SRR1", "format": "sra"}}
    manifest["directory"] = "../data"
    assert not locked_matches(manifest, before)
    after = plan(manifest, before, resolve, refresh={"fresh"})
    assert set(resolve.calls) == {("reference", "fresh"), ("reference", "change"), ("reads", "move")}
    assert {p["name"] for p in after["packages"]} == {"move", "fresh", "change", "same"}
    assert locked_matches(manifest, after)
    resolve.calls.clear()
    manifest["directory"] = "/external"
    assert not locked_matches(manifest, after)
    relocated = plan(manifest, after, resolve)
    assert relocated["packages"] == after["packages"]
    assert resolve.calls == []


def test_invalid_refresh_fails_before_any_resolution():
    resolve = Resolver()
    with pytest.raises(SpecError, match="unknown"):
        plan({"version": 1, "reference": {"ok": {}}}, None, resolve, refresh=["missing"])
    assert resolve.calls == []
