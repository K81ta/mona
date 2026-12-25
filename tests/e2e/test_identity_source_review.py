"""Archive provenance and explicit occurrence continuity through the real CLI."""

import json
from dataclasses import replace
from hashlib import md5
from urllib.parse import urlsplit

import pytest
from lifecycle_fixtures import invoke, project_cli, sequencing_archive, snapshot

from mona.core.models import Source
from mona.core.snapshot import write_snapshot
from mona.resolution.export import NormalizedListing


def _rename_member(origin, row, member):
    old_url = row["fastq_ftp"]
    old_member = old_url.rsplit("/", 1)[-1]
    new_url = f"{old_url.removesuffix(old_member)}{member}"
    old_path, new_path = (urlsplit(url).path for url in (old_url, new_url))
    origin.payloads[new_path] = origin.payloads[old_path]
    row["fastq_ftp"] = new_url
    return new_path


def test_unbound_local_and_ena_share_identity_before_and_after_rebinding_and_revision(
    tmp_path, mona_cli, mona_origin
):
    (row,) = sequencing_archive(mona_origin, 1)
    accession = row["run_accession"]
    path = urlsplit(row["fastq_ftp"]).path
    prior, fresh = (tmp_path / name for name in ("prior", "fresh"))
    for root in (prior, fresh):
        invoke(mona_cli, "init", root)
    (prior / "data.fastq.gz").write_bytes(mona_origin.payloads[path])
    local = project_cli(mona_cli, prior)
    direct = project_cli(mona_cli, fresh)
    local("add", "local:data.fastq.gz", "--key", "sample")
    local("sync", "--offline")
    original = snapshot(prior)
    local("remove", "sample")
    local("add", f"ena:{accession}", "--key", "sample", "--output", "data.fastq.gz")
    local("update", "--rebind", original.inputs[0].id)
    rebound = snapshot(prior)
    direct("add", f"ena:{accession}", "--key", "sample")
    direct("sync")
    final = snapshot(fresh)
    assert not (original.bindings or rebound.bindings or final.bindings)
    assert rebound.snapshot_id != original.snapshot_id
    assert rebound.inputs[0].sources == final.inputs[0].sources
    assert final.inputs[0].sources[0].metadata["read_role"] == "single"
    assert rebound.inputs[0].id == original.inputs[0].id != final.inputs[0].id
    assert (
        rebound.inputs[0].content
        == final.inputs[0].content
        == original.inputs[0].content
    )
    assert (
        rebound.inputs[0].role
        == final.inputs[0].role
        == original.inputs[0].role
        == "file"
    )
    assert rebound.dataset_id == final.dataset_id == original.dataset_id

    local("update", "--allow-content-change", "--target", tmp_path / "refresh")
    refreshed = snapshot(prior)
    assert refreshed == rebound

    direct("binding", "set", "single", "Unpaired", "read=request:sample")
    direct("sync")
    single = snapshot(fresh)
    assert single.inputs == final.inputs
    assert single.dataset_id != final.dataset_id
    listing = direct("list", "--table", "inputs")
    assert listing["details"]["items"][0]["read_role"] == "read"


def test_explicit_pair_declares_roles_independently_of_filename_evidence(
    tmp_path, mona_cli, mona_origin
):
    (row,) = sequencing_archive(mona_origin, 1, paired=True)
    accession = row["run_accession"]
    new_urls = []
    for index, url in enumerate(row["fastq_ftp"].split(";"), 1):
        new_url = url.replace(
            f"{accession}_{index}.fastq.gz", f"submitted_R{index}_lane.fastq.gz"
        )
        mona_origin.payloads[urlsplit(new_url).path] = mona_origin.payloads[
            urlsplit(url).path
        ]
        new_urls.append(new_url)
    row["fastq_ftp"] = ";".join(new_urls)
    root = tmp_path / "project"
    invoke(mona_cli, "init", root)
    run = project_cli(mona_cli, root)
    run("add", f"ena:{accession}", "--key", "reads")
    run(
        "binding",
        "set",
        "pair",
        "Pair",
        "R1=request:reads#submitted_R2_lane.fastq.gz",
        "R2=request:reads#submitted_R1_lane.fastq.gz",
    )
    run("sync")
    fixed = snapshot(root)
    logical = {item.id: item for item in fixed.inputs}
    listing = run("list", "--output", tmp_path / "listing")
    assert listing["summary"]["tables"]["inputs"] == 2
    exported = json.loads((tmp_path / "listing" / "normalized.json").read_bytes())[
        "tables"
    ]
    analysis = {row["logical_input_id"]: row["read_role"] for row in exported["inputs"]}
    observations = {
        (row["logical_input_id"], row["field"]): row["value"]
        for row in exported["source_metadata"]
    }
    (binding,) = fixed.bindings
    for child, observed in zip(binding.children, ("R2", "R1"), strict=True):
        assert logical[child.ref].role == "file"
        assert (
            logical[child.ref].sources[0].member
            == f"submitted_{observed}_lane.fastq.gz"
        )
        assert analysis[child.ref] == child.role
        assert observations[child.ref, "read_role"] == observed
        assert observations[child.ref, "read_role_basis"] == "filename"


@pytest.mark.parametrize("change_bytes", [False, True])
def test_rebind_unique_remainder_of_multi_member_request(
    tmp_path, mona_cli, mona_origin, change_bytes
):
    rows = sequencing_archive(mona_origin, 2)
    study = rows[0]["study_accession"]
    root = tmp_path / "project"
    invoke(mona_cli, "init", root)
    run = project_cli(mona_cli, root)
    run("add", f"ena:{study}", "--key", "study")
    run("sync")
    old = snapshot(root)
    old_members = {item.sources[0].accession: item for item in old.inputs}
    first, second = [row["run_accession"] for row in rows]
    previous = old_members[second]
    changed_member = f"{second}_renamed.fastq.gz"
    updated_path = _rename_member(mona_origin, rows[1], changed_member)
    if change_bytes:
        already_pinned = mona_origin.payloads[updated_path]
        different = bytes([already_pinned[0] ^ 1]) + already_pinned[1:]
        mona_origin.payloads[updated_path] = different
        rows[1]["fastq_md5"] = md5(different, usedforsecurity=False).hexdigest()

    run("remove", "study")
    run(
        "add",
        f"ena:{study}",
        "--key",
        "study",
        "--member",
        f"{first}.fastq.gz",
        "--member",
        changed_member,
    )
    rejected = run("update", state="unresolved")
    assert any(row["code"] == "source_ambiguous" for row in rejected["diagnostics"])
    assert snapshot(root) == old
    before = mona_origin.body_calls.copy()
    result = run(
        "update", "--rebind", previous.id, state="failed" if change_bytes else "success"
    )
    assert set(mona_origin.body_calls - before) == {updated_path}
    if change_bytes:
        assert any(row["code"] == "content_mismatch" for row in result["diagnostics"])
        assert snapshot(root) == old
    else:
        current = snapshot(root)
        members = {item.sources[0].accession: item for item in current.inputs}
        assert members[first] == old_members[first]
        assert members[second].id == previous.id
        assert members[second].sources[0].member == changed_member
        assert members[second].path == previous.path
        assert members[second].content == previous.content
        assert current.dataset_id == old.dataset_id
        assert current.snapshot_id != old.snapshot_id


@pytest.mark.parametrize("same_member", [False, True])
def test_rebind_two_unmatched_members_requires_exact_mappings(
    tmp_path, mona_cli, mona_origin, same_member
):
    rows = sequencing_archive(mona_origin, 2)
    study = rows[0]["study_accession"]
    root = tmp_path / "project"
    invoke(mona_cli, "init", root)
    run = project_cli(mona_cli, root)
    run("add", f"ena:{study}", "--key", "study")
    run("sync")
    old = snapshot(root)
    changed = {}
    for row in rows:
        accession = row["run_accession"]
        member = "renamed.fastq.gz" if same_member else f"{accession}_renamed.fastq.gz"
        changed[accession] = (member, _rename_member(mona_origin, row, member))
    run("remove", "study")
    run(
        "add",
        f"ena:{study}",
        "--key",
        "study",
        *(
            arg
            for member in sorted({member for member, _ in changed.values()})
            for arg in ("--member", member)
        ),
    )

    first, second = old.inputs
    assert first.content != second.content
    before = mona_origin.body_calls.copy()
    for selected in ((first,), (first, second)):
        ambiguous = run(
            "update",
            *(arg for item in selected for arg in ("--rebind", item.id)),
            state="unresolved",
        )
        assert any(
            row["code"] == "source_ambiguous" for row in ambiguous["diagnostics"]
        )
        assert snapshot(root) == old
    assert mona_origin.body_calls == before

    if same_member:
        ambiguous = run(
            "update",
            "--rebind-member",
            f"{first.id}=renamed.fastq.gz",
            state="unresolved",
        )
        assert any(
            row["code"] == "source_ambiguous" for row in ambiguous["diagnostics"]
        )
        assert snapshot(root) == old
        assert mona_origin.body_calls == before

    def mapping(item, destination):
        accession = destination.sources[0].accession
        member = changed[accession][0]
        coordinate = f"{accession}#{member}" if same_member else member
        return "--rebind-member", f"{item.id}={coordinate}"

    options = (*mapping(first, first), *mapping(second, second))
    approval = run(
        "plan",
        "--operation",
        "update",
        "--approve",
        "--max-download-bytes",
        str(sum(item.content.size for item in old.inputs)),
        *options,
    )["summary"]["approval_id"]
    wrong = run(
        "update",
        "--approval",
        approval,
        *mapping(first, second),
        *mapping(second, first),
        state="failed",
    )
    assert any(row["code"] == "approval_mismatch" for row in wrong["diagnostics"])
    assert snapshot(root) == old
    assert mona_origin.body_calls == before

    run("update", "--approval", approval, *options)
    new = snapshot(root)
    current = {item.id: item for item in new.inputs}
    assert set(current) == {item.id for item in old.inputs}
    for item in old.inputs:
        rebound = current[item.id]
        assert rebound.path == item.path
        assert rebound.content == item.content
        assert rebound.sources[0].accession == item.sources[0].accession
        assert rebound.sources[0].member == changed[item.sources[0].accession][0]
    assert new.dataset_id == old.dataset_id
    assert set(mona_origin.body_calls - before) == {
        path for _, path in changed.values()
    }


@pytest.mark.parametrize("selected", [False, True])
def test_normalized_cli_keeps_all_geo_origins(tmp_path, mona_cli, selected):
    root = tmp_path / "project"
    invoke(mona_cli, "init", root)
    cli = project_cli(mona_cli, root)
    (root / "data.txt").write_bytes(b"synthetic input\n")
    cli("add", "local:data.txt", "--key", "sample")
    cli("sync", "--offline")
    old = snapshot(root)
    metadata = {"geo_sample": "GSM2", "geo_series": "GSE2"} if selected else {}
    origins = Source(
        "ena",
        "ERR1",
        "ena_fastq",
        "data.txt",
        metadata=metadata,
        geo_samples=("GSM1", "GSM2"),
        geo_series_accessions=("GSE1", "GSE2"),
    )
    archived = replace(
        old, inputs=(replace(old.inputs[0], sources=(origins, Source("local"))),)
    )
    fixture = root / "geo.mona.json"
    write_snapshot(fixture, archived)
    output = tmp_path / "listing"
    cli("list", fixture, "--output", output)
    listing = json.loads((output / "normalized.json").read_bytes())
    from_tsv = NormalizedListing.from_tsv(
        {file.name: file.read_bytes() for file in output.glob("*.tsv")}
    )
    assert from_tsv.to_dict() == listing
    tables = listing["tables"]
    (source,) = (row for row in tables["sources"] if row["provider"] == "ena")
    links = tables["source_geo_origins"]
    assert {(row["logical_input_id"], row["source_index"]) for row in links} == {
        (old.inputs[0].id, source["source_index"]),
    }
    assert {(row["accession_type"], row["accession"]) for row in links} == {
        ("GSM", "GSM1"),
        ("GSM", "GSM2"),
        ("GSE", "GSE1"),
        ("GSE", "GSE2"),
    }
    assert len(links) == 4
    singular = {
        row["field"]: row["value"]
        for row in tables["source_metadata"]
        if row["source_index"] == source["source_index"]
        and row["field"] in ("geo_sample", "geo_series")
    }
    assert singular == (
        metadata if selected else {"geo_sample": None, "geo_series": None}
    )
