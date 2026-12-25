from __future__ import annotations

import json
from dataclasses import replace

import pytest

from mona.contracts.common import InputScope, Selector, SelectorKind
from mona.contracts.diagnostics import ErrorCode
from mona.core.binding import Binding, Child
from mona.core.canonical import ValidationError, digest
from mona.core.models import Content, LogicalInput, Selection, Source
from mona.core.pending import PendingResolution
from mona.core.snapshot import RequestResolution, Snapshot
from mona.core.state import Availability, Verification, WorkspaceEntry, WorkspaceState
from mona.resolution.export import (
    IncompleteListingError,
    NormalizedListing,
    normalize_listing,
)


@pytest.fixture
def listed_definition():
    archive = Source(
        "ena", "ERR41", "ena_fastq", "submitted name.fastq.gz", url="https://ftp.ebi.ac.uk/data/reads.gz",
        metadata={
            "geo_series": "GSE77", "geo_sample": "GSM81", "archive_sample": "ERS90", "experiment": "ERX10",
            "run": "ERR41", "read_role": "R2", "read_role_basis": "filename",
        },
        checksums={"md5": "b" * 32},
    )
    mirror = Source("url", url="https://example.org/mirror.fastq.gz")
    local = Source("local")
    inputs = (
        LogicalInput("left", "data/read 1.fq", (archive, mirror), Content.from_bytes(b"two")),
        LogicalInput("right", "data/read 2.fq", (archive,), Content.from_bytes(b"two")),
        LogicalInput("genome", "refs/v1.fa", (local,), Content.from_bytes(b"")),
        LogicalInput(
            "annotation", "refs/v1.gtf",
            (Source("ensembl", "GRC1", "gtf", "gene set.gtf", metadata={"assembly": "GRC1", "release": "104"}),),
            Content.from_bytes(b"gtf"), "annotation",
        ),
    )
    bindings = (
        Binding("pair", "Pair", (Child("R1", "left"), Child("R2", "right"))),
        Binding("run", "Run", (Child("pair", "pair"),)),
        Binding("cow", "Sample", (Child("run", "run"),), sample_key="sample é", label='Sample "24"'),
        Binding("references", "ReferenceSet", (Child("genome", "genome"), Child("annotation", "annotation"))),
        Binding("order", "OrderedGroup", (Child("member", "references"), Child("member", "cow"))),
    )
    requests = (
        RequestResolution("reads", digest("request", ["reads"]), ("left", "right")),
        RequestResolution("ref", digest("request", ["ref"]), ("genome", "annotation")),
    )
    selections = (Selection("pilot", ("left", "genome")), Selection("all reads", ("left", "right")), Selection("empty", ()))
    return Snapshot(inputs, requests, digest("intent", {}), selections, bindings)


def _tables(listing):
    return json.loads(listing.to_json())["tables"]


def test_normalized_formats_preserve_all_input_and_binding_relationships(listed_definition, tmp_path):
    snapshot = listed_definition
    workspace = WorkspaceState(snapshot.snapshot_id, tuple(
        WorkspaceEntry(item.id, item.path, Availability.AVAILABLE, Verification.VERIFIED)
        for item in snapshot.inputs
    ))
    listing = normalize_listing(snapshot, workspace=workspace, root=tmp_path, require_complete=True, require_verified=True)
    table = _tables(listing)
    info, = table["definition"]
    assert (info["snapshot_id"], info["dataset_id"]) == (snapshot.snapshot_id, snapshot.dataset_id)
    assert info["complete"] is True and info["verified"] is True
    inputs = {row["logical_input_id"]: row for row in table["inputs"]}
    assert inputs["left"]["actual_path"] == str(tmp_path / "data/read 1.fq")
    assert inputs["left"]["read_role"] == "R1"
    assert inputs["left"]["paired_input_id"] == "right"
    assert inputs["left"]["pair_binding_id"] == "pair"
    assert inputs["left"]["logical_sample_id"] == "cow"
    assert inputs["left"]["logical_sample_key"] == "sample é"
    assert inputs["genome"]["file_size"] == 0
    assert inputs["genome"]["read_role_state"] == "not_applicable"
    assert inputs["genome"]["paired_input_state"] == "not_applicable"
    assert {"name": "empty"} in table["selections"]
    assert {row["name"] for row in table["selection_membership"] if row["logical_input_id"] == "left"} == {
        "all reads", "pilot",
    }
    order = [row for row in table["binding_edges"] if row["binding_id"] == "order"]
    assert [(row["position"], row["child_id"], row["child_type"]) for row in order] == [
        (0, "references", "binding"), (1, "cow", "binding"),
    ]

    sources = [row for row in table["sources"] if row["logical_input_id"] == "left"]
    assert {row["provider"] for row in sources} == {"ena", "url"}
    mirror = next(row for row in sources if row["provider"] == "url")
    assert mirror["accession"] is None and mirror["accession_state"] == "not_applicable"
    archive = next(row for row in sources if row["provider"] == "ena")
    assert archive["member"] == "submitted name.fastq.gz"
    assert archive["accession"] == "ERR41"
    metadata = {
        row["field"]: (row["value"], row["state"]) for row in table["source_metadata"]
        if (row["logical_input_id"], row["source_index"]) == ("left", archive["source_index"])
    }
    assert metadata["run"] == ("ERR41", "known")
    assert metadata["experiment"] == ("ERX10", "known")
    assert metadata["archive_sample"] == ("ERS90", "known")
    assert metadata["geo_sample"] == ("GSM81", "known")
    assert metadata["geo_series"] == ("GSE77", "known")
    assert metadata["read_role"] == ("R2", "known")
    assert metadata["read_role_basis"] == ("filename", "known")
    assert metadata["release"] == (None, "unknown")
    annotations = {
        row["field"]: row["value"] for row in table["source_metadata"] if row["logical_input_id"] == "annotation"
    }
    assert (annotations["assembly"], annotations["release"]) == ("GRC1", "104")
    assert table["source_checksums"][0]["digest"] == "b" * 32
    assert NormalizedListing.from_tsv(listing.to_tsv()) == listing


def test_tsv_round_trips_line_breaks_tabs_quotes_empty_and_null_as_distinct_values(listed_definition):
    listing = normalize_listing(listed_definition)
    strings = ('lines\twith\r\n"quotes"', "", None, r"\N", r"\\string")
    tables = tuple(
        replace(table, rows=tuple(("left", 0, str(i), value, "known") for i, value in enumerate(strings)))
        if table.name == "source_metadata" else table
        for table in listing.tables
    )
    example = NormalizedListing(tables)
    decoded = NormalizedListing.from_tsv(example.to_tsv())
    assert decoded == example
    source_rows = _tables(decoded)["source_metadata"]
    assert tuple(row["value"] for row in source_rows) == strings
    with pytest.raises(ValidationError, match="all listing tables"):
        NormalizedListing.from_tsv({"definition.tsv": example.to_tsv()["definition.tsv"]})


def test_incomplete_analysis_listing_retains_missing_and_unpinned_occurrences(listed_definition, tmp_path):
    snapshot = listed_definition
    pending = PendingResolution(
        tuple(replace(item, content=None) if item.id == "right" else item for item in snapshot.inputs),
        snapshot.requests, snapshot.intent_fingerprint, selections=snapshot.selections, bindings=snapshot.bindings,
    )
    workspace = WorkspaceState(entries=(
        WorkspaceEntry("left", "data/read 1.fq", Availability.MISSING, Verification.NOT_CHECKED),
    ))
    scope = InputScope(False, (Selector(SelectorKind.SELECTION, "all reads"),))
    with pytest.raises(IncompleteListingError) as incomplete:
        normalize_listing(pending, scope, workspace=workspace, root=tmp_path, require_complete=True)
    listing = incomplete.value.listing
    table = _tables(listing)
    rows = {row["logical_input_id"]: row for row in table["inputs"]}
    assert set(rows) == {"left", "right"}
    assert rows["left"]["actual_path_state"] == "not_acquired"
    assert rows["left"]["content_state"] == "known"
    assert rows["right"]["actual_path_state"] == "unknown"
    assert rows["right"]["content_state"] == "not_acquired"
    assert rows["right"]["file_size"] is None and rows["right"]["sha256"] is None
    assert table["definition"][0]["snapshot_id_state"] == "not_acquired"
    assert table["definition"][0]["complete"] is False
    assert [(d.logical_input_id, d.code) for d in listing.diagnostics] == [
        ("left", ErrorCode.CONTENT_MISSING), ("right", ErrorCode.UNPINNED_INPUT),
    ]
    assert NormalizedListing.from_tsv(listing.to_tsv()) == listing


def test_listing_does_not_reuse_verification_from_a_different_snapshot(listed_definition, tmp_path):
    snapshot = listed_definition
    workspace = WorkspaceState("snapshot:sha256:" + "1" * 64, (
        WorkspaceEntry("left", "data/read 1.fq", Availability.AVAILABLE, Verification.VERIFIED),
    ))
    scope = InputScope(False, (Selector(SelectorKind.LOGICAL_INPUT, "left"),))
    listing = normalize_listing(snapshot, scope, workspace=workspace, root=tmp_path)
    [row] = _tables(listing)["inputs"]
    assert row["availability"] == "unknown"
    assert row["actual_path"] is None
    assert row["verification"] == "unknown"
    [pair] = [entry for entry in _tables(listing)["bindings"] if entry["binding_id"] == "pair"]
    assert pair["kind"] == "PartialPair"
