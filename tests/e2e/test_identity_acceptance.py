"""Acceptance tests for portable definitions and the identities derived from them."""

import json
from collections import Counter
from contextlib import contextmanager
from dataclasses import replace
from gzip import compress, decompress
from hashlib import md5
from pathlib import Path
from threading import Event
from urllib.parse import urlsplit

import httpx
import pytest
from lifecycle_fixtures import (
    STUDY,
    add_reference,
    gencode_archive,
    run_number,
    sequencing_archive,
)

from mona.core.binding import Binding, Child
from mona.core.intent import dumps_intent, read_intent
from mona.core.models import Content, Selection, Source
from mona.core.pending import read_pending
from mona.core.snapshot import (
    Citation,
    SnapshotMetadata,
    loads_snapshot,
    read_snapshot,
    write_snapshot,
)
from mona.storage.cache import PrivateCache
from mona.storage.service import StorageService
from mona.storage.transfer import TransferEngine

_VECTORS = {
    case["name"]: case["snapshot"]
    for case in json.loads(
        (Path(__file__).parents[1] / "fixtures/core/vectors-v1.json").read_text()
    )["cases"]
}


def _ok(cli, *args, **kwargs):
    code, result = cli(*args, **kwargs)
    assert code == 0 and result["status"] == "success", result
    return result


def _codes(result):
    return {row["code"] for row in result["diagnostics"]}


def _vector(name):
    return loads_snapshot(json.dumps(_VECTORS[name]))


def test_at01_cli_diff_ignores_formatting_and_classifies_intent_edits(
    tmp_path, mona_cli, mona_origin
):
    project = tmp_path / "project"
    _ok(mona_cli, "init", project)
    archive = mona_origin.url
    body = b"fixed data"
    for member in ("a", "b"):
        mona_origin.payloads["/" + member] = body + member.encode()
        _ok(
            mona_cli,
            "--project",
            project,
            "add",
            archive + "/" + member,
            "--key",
            member,
            "--output",
            member + ".bin",
        )
    _ok(mona_cli, "--project", project, "sync")
    snapshot_path = project / "inputs.mona.json"
    current = snapshot_path.read_bytes()
    intent_path = project / "mona.toml"
    canonical = intent_path.read_text()
    intent_path.write_text(
        "# Research inputs\n\n" + canonical.replace(" = ", "  =  ") + "\n# keep\n"
    )
    diff = _ok(mona_cli, "--project", project, "diff", "--details")
    assert diff["summary"]["changes"] == 0
    assert diff["delta"]["changes"] == []
    assert (
        read_intent(intent_path).fingerprint
        == read_snapshot(snapshot_path).intent_fingerprint
    )

    def assert_changes(kinds):
        result = _ok(mona_cli, "--project", project, "diff", "--details")
        assert set(result["summary"]["counts"]) == set(kinds)
        assert {row["kind"] for row in result["details"]["items"]} == set(kinds)
        assert snapshot_path.read_bytes() == current
        intent_path.write_text(canonical)

    _ok(mona_cli, "--project", project, "add", "local:novel.bin", "--key", "novel")
    assert_changes({"request_added"})
    intent_path.write_text(
        canonical.replace('output = "a.bin"', 'output = "elsewhere/a.bin"')
    )
    assert_changes({"request_changed", "placement_changed"})
    digest = Content.from_bytes(mona_origin.payloads["/a"]).sha256
    draft = read_intent(intent_path)
    source = next(request for request in draft.requests if request.key == "a")
    mirror = replace(
        source, url=archive + "/mirror", expected_checksums={"sha256": digest}
    )
    intent_path.write_text(dumps_intent(draft.with_request(mirror)))
    assert_changes({"request_changed", "source_changed"})
    _ok(mona_cli, "--project", project, "selection", "create", "pilot", "a")
    assert_changes({"selection_changed"})
    _ok(
        mona_cli,
        "--project",
        project,
        "binding",
        "set",
        "lanes",
        "GenericGroup",
        "member=a",
    )
    assert_changes({"binding_changed"})
    assert mona_origin.body_calls == {"/a": 1, "/b": 1}


def test_at03_cli_identity_changes_follow_all_definition_and_workspace_rules(
    tmp_path, mona_cli, mona_origin
):
    single = _vector("single-content")
    item = single.inputs[0]
    mirror = Source("url", url="https://archive.example.org/mirror")
    selected = _vector("multiple-selections")
    many = _vector("unordered-group")
    reduced = replace(
        many,
        inputs=tuple(entry for entry in many.inputs if entry.id == "one"),
        bindings=(),
        requests=tuple(replace(request, members=("one",)) for request in many.requests),
    )
    cases = [
        ("relative-placement", single, _vector("placement-change"), True, True),
        ("local-to-public", single, _vector("source-rebinding"), True, True),
        (
            "mirror",
            single,
            replace(single, inputs=(replace(item, sources=(*item.sources, mirror)),)),
            True,
            True,
        ),
        (
            "presentation",
            single,
            replace(
                single,
                metadata=SnapshotMetadata(
                    description="Study data",
                    citations=(Citation("Reference article"),),
                ),
            ),
            True,
            True,
        ),
        (
            "logical-id",
            single,
            replace(
                single,
                inputs=(replace(item, id="new-id"),),
                requests=(replace(single.requests[0], members=("new-id",)),),
            ),
            True,
            True,
        ),
        ("selection-add", single, selected, True, True),
        (
            "selection-rename",
            selected,
            replace(
                selected,
                selections=(
                    Selection("renamed", selected.selections[0].members),
                    *selected.selections[1:],
                ),
            ),
            True,
            True,
        ),
        (
            "binding",
            single,
            replace(
                single,
                bindings=(Binding("group", "GenericGroup", (Child("member", "one"),)),),
            ),
            True,
            False,
        ),
        (
            "pairing",
            _vector("paired-reads"),
            _vector("swapped-pair-assignment"),
            True,
            False,
        ),
        ("subset", many, reduced, False, False),
        ("multiplicity", single, _vector("same-content-twice"), True, False),
        (
            "revision",
            single,
            replace(single, inputs=(replace(item, content=Content.from_bytes(b"B")),)),
            False,
            False,
        ),
        (
            "compression",
            *(
                replace(
                    single,
                    inputs=(
                        replace(
                            item,
                            content=Content.from_bytes(
                                compress(b"same expanded bytes", mtime=mtime),
                            ),
                        ),
                    ),
                )
                for mtime in (1, 2)
            ),
            False,
            False,
        ),
    ]
    for label, before, after, same_content_set, same_dataset in cases:
        outputs = []
        for marker, definition in (("before", before), ("after", after)):
            path = tmp_path / f"{label}-{marker}.mona.json"
            copy = tmp_path / f"{label}-{marker}-copy.mona.json"
            write_snapshot(path, definition)
            observed = _ok(mona_cli, "snapshot", "create", copy, "--snapshot", path)
            saved = read_snapshot(copy)
            assert (
                observed["summary"]["dataset_id"]
                == saved.dataset_id
                == definition.dataset_id
            )
            assert (
                observed["summary"]["snapshot_id"]
                == saved.snapshot_id
                == definition.snapshot_id
            )
            outputs.append(saved)
        before, after = outputs
        contents = tuple(
            {entry.content.id for entry in saved.inputs} for saved in outputs
        )
        assert (contents[0] == contents[1]) is same_content_set, label
        assert (before.dataset_id == after.dataset_id) is same_dataset, label
        assert before.snapshot_id != after.snapshot_id, label
        if label == "subset":
            assert contents[0] > contents[1], label
        if label == "multiplicity":
            assert len(before.inputs) == 1 and len(after.inputs) == 2, label

    project = tmp_path / "workspace"
    _ok(mona_cli, "init", project)
    mona_origin.payloads["/file"] = b"portable content"
    _ok(mona_cli, "--project", project, "add", mona_origin.url + "/file")
    _ok(mona_cli, "--project", project, "sync")
    original = read_snapshot(project / "inputs.mona.json")
    (project / "file").rename(project / "moved")
    _ok(mona_cli, "--project", project, "rediscover", project, "--apply", "--offline")
    assert read_snapshot(project / "inputs.mona.json") == original
    assert (
        Content.from_bytes((project / "moved").read_bytes())
        == original.inputs[0].content
    )
    _ok(mona_cli, "--project", project, "sync", "--offline")
    _ok(mona_cli, "--project", project, "release", "file")
    assert not (project / "file").exists()
    assert read_snapshot(project / "inputs.mona.json") == original
    assert mona_origin.body_calls == {"/file": 1}


@pytest.mark.parametrize(
    "indent,sort_keys", [(9, False), (2, True)], ids=("indent", "keys")
)
def test_at04_cli_accepts_cosmetic_json_edits(tmp_path, mona_cli, indent, sort_keys):
    wire = _VECTORS["sample-multiple-runs"]
    supplied = tmp_path / "edited.mona.json"
    supplied.write_text(json.dumps(wire, indent=indent, sort_keys=sort_keys))
    output = tmp_path / "normalized.mona.json"
    accepted = _ok(mona_cli, "snapshot", "create", output, "--snapshot", supplied)
    assert read_snapshot(output).to_dict() == wire
    assert accepted["summary"]["snapshot_id"] == wire["snapshot_id"]
    assert accepted["summary"]["dataset_id"] == wire["dataset_id"]


@pytest.mark.parametrize(
    "case",
    (
        "duplicate-key",
        "invalid-reference",
        "content-hash",
        "remove-member",
        "selection",
        "binding",
        "source",
        "version",
        "snapshot-id",
        "dataset-id",
    ),
)
def test_at04_cli_rejects_damaged_definitions_before_restore(
    tmp_path, mona_cli, mona_origin, case
):
    original = _vector("paired-reads")
    wire = replace(original, selections=(Selection("pilot", ("one",)),)).to_dict()
    if case == "invalid-reference":
        wire["bindings"][0]["children"][0]["ref"] = "does-not-exist"
    if case == "content-hash":
        wire["inputs"][0]["content"]["sha256"] = "0" * 64
    if case == "remove-member":
        wire["inputs"].pop()
    if case == "selection":
        wire["selections"][0]["members"] = ["two"]
    if case == "binding":
        wire["bindings"] = _VECTORS["swapped-pair-assignment"]["bindings"]
    if case == "source":
        wire["inputs"][0]["sources"] = [
            {"provider": "url", "url": mona_origin.url + "/considered"}
        ]
    if case == "version":
        wire["schema"] = "mona.snapshot/999"
    if case == "snapshot-id":
        wire["snapshot_id"] = "snapshot:sha256:" + "0" * 64
    if case == "dataset-id":
        wire["dataset_id"] = "mona.dataset/1:sha256:" + "0" * 64
    serialized = json.dumps(wire)
    if case == "duplicate-key":
        serialized = '{"schema": "mona.snapshot/1", ' + serialized[1:]

    snapshot = tmp_path / "damaged.mona.json"
    snapshot.write_text(serialized)
    target = tmp_path / "restore"
    code, failure = mona_cli("restore", snapshot, "--target", target)
    assert code != 0 and failure["status"] == "failed"
    assert _codes(failure) == {"invalid_snapshot"}
    assert not target.exists()
    assert snapshot.read_text() == serialized
    assert not mona_origin.body_calls and not mona_origin.metadata_calls


def test_at06_cli_pins_original_and_archive_generated_bytes_separately(
    tmp_path, mona_cli, mona_origin
):
    (row,) = sequencing_archive(mona_origin, 1)
    run = row["run_accession"]
    member = f"{run}.fastq.gz"
    generated_path = urlsplit(row["fastq_ftp"]).path
    submitted_path = f"/submitted/{member}"
    submitted = compress(b"@submitted\nACTGAA\n+\nIIIIII\n", mtime=0)
    mona_origin.payloads[submitted_path] = submitted
    row.update(
        submitted_ftp=mona_origin.url + submitted_path,
        submitted_bytes=str(len(submitted)),
        submitted_md5=md5(submitted, usedforsecurity=False).hexdigest(),
        submitted_format="FASTQ",
        submitted_file_role="single",
    )

    def archive_report(request):
        assert request.url.params["accession"] == run
        fields = request.url.params["fields"].split(",")
        return httpx.Response(
            200, json=[{field: row[field] for field in fields if field in row}]
        )

    mona_origin.metadata_routes[
        "GET", "www.ebi.ac.uk", "/ena/portal/api/filereport"
    ] = archive_report

    project = tmp_path / "reads"
    _ok(mona_cli, "init", project)
    for distribution, path in (
        ("ena_fastq", "generated.fq.gz"),
        ("submitted", "original.fq.gz"),
    ):
        _ok(
            mona_cli,
            "--project",
            project,
            "add",
            f"ena:{run}",
            "--distribution",
            distribution,
            "--key",
            distribution,
            "--member",
            member,
            "--output",
            path,
        )
    _ok(mona_cli, "--project", project, "sync")
    snapshot = read_snapshot(project / "inputs.mona.json")
    by_distribution = {item.sources[0].distribution: item for item in snapshot.inputs}
    assert set(by_distribution) == {"ena_fastq", "submitted"}
    generated, original = by_distribution["ena_fastq"], by_distribution["submitted"]
    assert all(
        item.sources[0].accession == run and item.sources[0].member == member
        for item in (generated, original)
    )
    assert generated.id != original.id and generated.content.id != original.content.id
    assert generated.content == Content.from_bytes(mona_origin.payloads[generated_path])
    assert original.content == Content.from_bytes(submitted)
    assert all(
        Content.from_bytes((project / item.path).read_bytes()) == item.content
        for item in snapshot.inputs
    )
    assert mona_origin.body_calls == {generated_path: 1, submitted_path: 1}


def test_at07_cli_strict_verification_rejects_recompression(tmp_path, mona_cli):
    project = tmp_path / "reads"
    _ok(mona_cli, "init", project)
    raw = b"@read\nACGT\n+\nIIII\n"
    expected, recompressed = (compress(raw, mtime=stamp) for stamp in (1, 2))
    assert expected != recompressed and decompress(expected) == decompress(recompressed)
    assert len(expected) == len(recompressed)
    path = project / "a.fastq.gz"
    path.write_bytes(expected)
    _ok(mona_cli, "--project", project, "add", "local:a.fastq.gz")
    _ok(mona_cli, "--project", project, "sync", "--offline")
    snapshot_path = project / "inputs.mona.json"
    pinned = read_snapshot(snapshot_path)
    _ok(mona_cli, "--project", project, "verify", "--offline")
    path.write_bytes(recompressed)
    code, failure = mona_cli("--project", project, "verify", "--offline", "--details")
    assert code != 0 and failure["status"] == "failed"
    assert "content_mismatch" in _codes(failure)
    assert read_snapshot(snapshot_path) == pinned
    assert pinned.inputs[0].content == Content.from_bytes(expected)


def test_at41_initial_ids_ignore_api_order_and_parallel_completion(
    tmp_path, mona_cli, mona_origin
):
    rows = sequencing_archive(mona_origin, 2000)
    expected_members = {run_number(index) for index in range(1, 2001)}
    adopted = []
    finalized = []
    serial_first = None
    for name, workers in (("serial", 1), ("parallel", 12)):
        project = tmp_path / name
        _ok(mona_cli, "init", project)
        _ok(
            mona_cli,
            "--project",
            project,
            "add",
            f"ena:{STUDY}",
            "--key",
            "reads",
            "--placement",
            "reads",
        )
        mona_origin.body_calls.clear()
        completed = []
        release_first = Event()

        @contextmanager
        def observe_body(
            location,
            *,
            completed=completed,
            blocked=serial_first,
            release=release_first,
            **options,
        ):
            path = urlsplit(location.url).path
            with mona_origin.open_body(location, **options) as body:
                yield body
            completed.append(path)
            if path != blocked:
                release.set()

        if serial_first:
            rows.reverse()
            mona_origin.body_barriers[serial_first] = (Event(), release_first)
        outcome, pending = mona_cli(
            "--project", project, "resolve", "--concurrency", workers
        )
        assert outcome != 0 and pending["status"] == "unresolved", pending
        record = read_pending(project / "mona.pending.json")
        ids = {item.sources[0].accession: item.id for item in record.inputs}
        assert set(ids) == expected_members and len(set(ids.values())) == len(
            expected_members
        )
        assert (
            len(record.unpinned) == len(expected_members) and not mona_origin.body_calls
        )
        adopted.append(ids)

        storage = StorageService(
            cache=PrivateCache(tmp_path / f"{name}-cache"),
            transfer=TransferEngine(retries=0, body_opener=observe_body),
        )
        target = tmp_path / f"{name}-materialized"
        _ok(
            mona_cli,
            "--project",
            project,
            "sync",
            "--concurrency",
            workers,
            "--exact",
            "--target",
            target,
            storage=storage,
        )
        fixed = read_snapshot(project / "inputs.mona.json")
        assert {item.sources[0].accession: item.id for item in fixed.inputs} == ids
        assert all(
            Content.from_bytes((target / item.path).read_bytes()) == item.content
            for item in fixed.inputs
        )
        assert sum(mona_origin.body_calls.values()) == len(expected_members)
        assert Counter(completed) == mona_origin.body_calls
        finalized.append(fixed)
        if serial_first:
            assert completed[0] != serial_first
        else:
            serial_first = completed[0]
    assert adopted[0] == adopted[1]
    assert finalized[0] == finalized[1]


def _local_inputs(tmp_path, cli, bodies):
    project = tmp_path / "study"
    _ok(cli, "init", project)
    for key, content in bodies.items():
        (project / f"{key}.bin").write_bytes(content)
        _ok(cli, "--project", project, "add", f"local:{key}.bin", "--key", key)
    return project


def test_at44_cli_dataset_id_distinguishes_r1_r2_pairing(tmp_path, mona_cli):
    project = _local_inputs(tmp_path, mona_cli, {key: key.encode() for key in "abcd"})

    def bind(name, r1, r2):
        _ok(
            mona_cli,
            "--project",
            project,
            "binding",
            "set",
            name,
            "Pair",
            f"R1={r1}",
            f"R2={r2}",
        )

    bind("pair-a", "a", "b")
    bind("pair-b", "c", "d")
    _ok(mona_cli, "--project", project, "sync", "--offline")
    before = read_snapshot(project / "inputs.mona.json")
    _ok(mona_cli, "--project", project, "binding", "delete", "pair-a")
    _ok(mona_cli, "--project", project, "binding", "delete", "pair-b")
    bind("pair-a", "a", "d")
    bind("pair-b", "c", "b")
    _ok(mona_cli, "--project", project, "sync", "--offline")
    after = read_snapshot(project / "inputs.mona.json")
    assert before.inputs == after.inputs
    by_key = {request.key: request.members[0] for request in after.requests}
    assert tuple(
        tuple(child.ref for child in pair.children) for pair in after.bindings
    ) == (
        (by_key["a"], by_key["d"]),
        (by_key["c"], by_key["b"]),
    )
    assert before.dataset_id != after.dataset_id
    assert before.snapshot_id != after.snapshot_id

    renames = {item.id: f"renamed-{index}" for index, item in enumerate(after.inputs)}
    equivalent = replace(
        after,
        inputs=tuple(replace(item, id=renames[item.id]) for item in after.inputs),
        requests=tuple(
            replace(
                request,
                members=tuple(renames[item] for item in request.members),
                layout=replace(request.layout, paths={renames[item]: path for item, path in request.layout.paths.items()}),
            )
            for request in after.requests
        ),
        bindings=tuple(
            replace(
                pair,
                children=tuple(
                    replace(child, ref=renames[child.ref]) for child in pair.children
                ),
            )
            for pair in after.bindings
        ),
    )
    renamed = tmp_path / "renamed.mona.json"
    write_snapshot(renamed, equivalent)
    accepted = _ok(
        mona_cli,
        "snapshot",
        "create",
        tmp_path / "copy.mona.json",
        "--snapshot",
        renamed,
    )
    assert accepted["summary"]["dataset_id"] == after.dataset_id
    assert accepted["summary"]["snapshot_id"] != after.snapshot_id


@pytest.mark.parametrize(
    "case", ("cycle", "self", "multiple-parents", "missing", "wrong-role", "wrong-kind")
)
def test_at46_cli_rejects_invalid_binding_forests_without_editing_definition(
    case, tmp_path, mona_cli
):
    project = _local_inputs(tmp_path, mona_cli, {"a": b"equal", "b": b"equal"})
    _ok(
        mona_cli,
        "--project",
        project,
        "binding",
        "set",
        "left",
        "GenericGroup",
        "member=a",
    )
    _ok(
        mona_cli,
        "--project",
        project,
        "binding",
        "set",
        "right",
        "GenericGroup",
        "member=left",
    )
    _ok(mona_cli, "--project", project, "sync", "--offline")
    intent, snapshot = (project / name for name in ("mona.toml", "inputs.mona.json"))
    previous = intent.read_bytes(), snapshot.read_bytes()
    change = {
        "cycle": ("left", "GenericGroup", "member=right"),
        "self": ("left", "GenericGroup", "member=left"),
        "multiple-parents": ("second-parent", "GenericGroup", "member=a"),
        "missing": ("left", "GenericGroup", "member=absent"),
        "wrong-role": ("pair", "Pair", "R1=a", "R3=b"),
        "wrong-kind": ("sample", "Sample", "run=b"),
    }[case]
    code, rejected = mona_cli("--project", project, "binding", "set", *change)
    assert code != 0 and rejected["status"] == "failed"
    assert _codes(rejected) <= {"invalid_binding", "target_not_found"} and _codes(
        rejected
    )
    assert (intent.read_bytes(), snapshot.read_bytes()) == previous


def test_at46_cli_keeps_distinct_explicit_occurrences_of_one_content(
    tmp_path, mona_cli
):
    project = _local_inputs(tmp_path, mona_cli, {"a": b"equal", "b": b"equal"})
    _ok(
        mona_cli, "--project", project, "binding", "set", "pair", "Pair", "R1=a", "R2=b"
    )
    _ok(mona_cli, "--project", project, "sync", "--offline")
    saved = read_snapshot(project / "inputs.mona.json")
    assert len(saved.inputs) == len({item.id for item in saved.inputs}) == 2
    assert len({item.content for item in saved.inputs}) == 1
    assert {child.ref for child in saved.bindings[0].children} == {
        item.id for item in saved.inputs
    }


@pytest.mark.parametrize("dataset", ("pair", "reference"))
def test_at50_cli_preserves_intentional_leaf_role_but_never_publishes_failed_full_set(
    dataset,
    tmp_path,
    mona_cli,
    mona_origin,
):
    if dataset == "pair":
        (row,) = sequencing_archive(mona_origin, 1, paired=True)
        paths = [urlsplit(url).path for url in row["fastq_ftp"].split(";")]
        chosen, unavailable = paths
        kept_role, complete_kind, partial_kind = "R1", "Pair", "PartialPair"

        def add(project):
            _ok(
                mona_cli,
                "--project",
                project,
                "add",
                f"ena:{row['run_accession']}",
                "--key",
                "reads",
            )
    else:
        gencode_archive(mona_origin)
        chosen = next(
            path
            for path in mona_origin.payloads
            if "/release_47/" in path and path.endswith("gtf.gz")
        )
        unavailable = next(
            path
            for path in mona_origin.payloads
            if "/release_47/" in path and path.endswith("fa.gz")
        )
        kept_role, complete_kind, partial_kind = (
            "annotation",
            "ReferenceSet",
            "PartialReferenceSet",
        )

        def add(project):
            add_reference(lambda *args: _ok(mona_cli, "--project", project, *args), 47)

    mona_origin.payloads.pop(unavailable)
    scope = tmp_path / "scoped"
    full = tmp_path / "full"
    for project in (scope, full):
        _ok(mona_cli, "init", project)
        add(project)
        code, planned = mona_cli("--project", project, "resolve")
        assert code != 0 and planned["status"] == "unresolved", planned
        if dataset == "pair":
            inputs = read_pending(project / "mona.pending.json").inputs
            assert all(item.role == "file" and item.sources[0].metadata["read_role_basis"] == "archive"
                       for item in inputs)
            pairing = {item.sources[0].metadata["read_role"]: item.path for item in inputs}
            assert pairing.keys() == {"R1", "R2"}
            _ok(
                mona_cli,
                "--project",
                project,
                "binding",
                "set",
                "paired",
                "Pair",
                f"R1={pairing['R1']}",
                f"R2={pairing['R2']}",
            )

    pending = read_pending(scope / "mona.pending.json")
    (relationship,) = (
        binding for binding in pending.bindings if binding.kind == complete_kind
    )
    (retained,) = (child for child in relationship.children if child.role == kept_role)
    intended = next(item for item in pending.inputs if item.id == retained.ref)
    status, acquired = mona_cli("--project", scope, "sync", "--input", intended.path)
    assert status != 0 and acquired["status"] == "partial", acquired
    assert mona_origin.body_calls == {chosen: 1}
    definition = tmp_path / "scoped.mona.json"
    _ok(
        mona_cli,
        "--project",
        scope,
        "snapshot",
        "create",
        definition,
        "--input",
        intended.path,
    )
    saved = read_snapshot(definition)
    (leaf,) = saved.inputs
    (part,) = (binding for binding in saved.bindings if binding.kind == partial_kind)
    assert leaf.id == intended.id and part.children == (Child(kept_role, leaf.id),)
    assert leaf.content == Content.from_bytes(mona_origin.payloads[chosen])

    body_attempts = mona_origin.body_calls[unavailable]
    code, failed = mona_cli(
        "--project", full, "sync", "--no-cache", "--concurrency", "1", "--details"
    )
    assert code != 0 and failed["status"] in {"failed", "partial", "unresolved"}, failed
    assert mona_origin.body_calls[unavailable] == body_attempts + 1
    assert not (full / "inputs.mona.json").exists()
    pending = read_pending(full / "mona.pending.json")
    assert len(pending.inputs) == 2 and len(pending.unpinned) == 1
    assert complete_kind in {binding.kind for binding in pending.bindings}
    invalid = tmp_path / "full.mona.json"
    code, blocked = mona_cli("--project", full, "snapshot", "create", invalid)
    assert code != 0 and blocked["status"] != "success" and not invalid.exists()


@pytest.mark.parametrize("name", tuple(_VECTORS))
def test_at53_cli_round_trips_fixed_snapshot_vectors(tmp_path, mona_cli, name):
    supplied = tmp_path / "vector.mona.json"
    canonical = tmp_path / "canonical.mona.json"
    wire = _VECTORS[name]
    supplied.write_text(
        json.dumps(wire, ensure_ascii=False, indent=3, sort_keys=True), encoding="utf-8"
    )
    answer = _ok(mona_cli, "snapshot", "create", canonical, "--snapshot", supplied)
    assert answer["summary"]["dataset_id"] == wire["dataset_id"]
    assert answer["summary"]["snapshot_id"] == wire["snapshot_id"]
    assert json.loads(canonical.read_text(encoding="utf-8")) == wire
