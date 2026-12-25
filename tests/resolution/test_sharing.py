from dataclasses import replace

import pytest

from mona.contracts.common import (
    ExecutionPolicy,
    InputScope,
    ProjectFiles,
    Selector,
    SelectorKind,
)
from mona.contracts.diagnostics import ErrorCode, OperationError
from mona.contracts.resolution import (
    ImportRequest,
    PlanOperation,
    PlanRequest,
    SnapshotImporter,
    SnapshotOrigin,
    SnapshotReference,
)
from mona.contracts.storage import StoreLookup
from mona.core.binding import Binding, Child
from mona.core.canonical import digest
from mona.core.intent import read_intent
from mona.core.models import Content, LogicalInput, Selection, Source
from mona.core.snapshot import (
    RequestResolution,
    Snapshot,
    SnapshotMetadata,
    read_snapshot,
    write_snapshot,
)
from mona.resolution.planning import ResolutionPlanner
from mona.resolution.sharing import SnapshotImporterService
from mona.resolution.three_way import ThreeWayDiffService

from .transactions import FileProjectTransaction

POLICY = ExecutionPolicy(offline=True)


def definition(*, r2_path="reads/r2.fq"):
    left = LogicalInput("left", "reads/r1.fq", (Source("url", url="https://data.example.org/r1"),), Content.from_bytes(b"a"), "R1")
    right = LogicalInput("right", r2_path, (Source("url", url="https://data.example.org/r2"),), Content.from_bytes(b"b"), "R2")
    unrelated = LogicalInput("other", "outside/private.bin", (Source("local"),), Content.from_bytes(b"c"))
    return Snapshot(
        (left, right, unrelated),
        (RequestResolution("source", digest("request", "source"), ("left", "right", "other")),),
        digest("intent", "original"),
        (Selection("left-only", ("left",)), Selection("data", ("left", "right")), Selection("unrelated", ("other",))),
        (Binding("pair", "Pair", (Child("R1", "left"), Child("R2", "right"))),),
        SnapshotMetadata("Unrelated lab title", "Unrelated notes", "https://example.org/license"),
    )


def _setup(tmp_path, snapshot):
    original = tmp_path / "other-project"
    original.mkdir()
    write_snapshot(original / "inputs.mona.json", snapshot)
    target = tmp_path / "target"
    target.mkdir()
    transaction = FileProjectTransaction()
    files = ProjectFiles(target, snapshot="shared.mona.json")
    importer = SnapshotImporterService(transaction)
    assert isinstance(importer, SnapshotImporter)
    return original, files, transaction, importer


class _NoDiscovery:
    def names(self):
        return ()

    def get(self, provider):
        raise AssertionError("Fixed import unexpectedly consulted the provider registry")


class _EmptyStore:
    def find(self, queries, *, policy):
        return tuple(StoreLookup(query.key, ()) for query in queries)


def _scope(kind, value):
    return InputScope(False, (Selector(kind, value),))


def test_at_28_selected_values_survive_deleted_original_and_repeated_import(tmp_path):
    snapshot = definition()
    original, files, transaction, importer = _setup(tmp_path, snapshot)
    source = SnapshotReference(SnapshotOrigin.LOCAL, str(original), expected_id=snapshot.snapshot_id)
    request = ImportRequest(source, transaction.view(files), _scope(SelectorKind.SELECTION, "left-only"), "copied")
    preview = importer.plan(request, policy=POLICY)
    assert not preview.diagnostics
    assert preview.definition is not None
    assert list(files.root.iterdir()) == []
    assert [item.id for item in preview.definition.inputs] == ["left"]
    assert preview.definition.inputs[0].path == "copied/reads/r1.fq"
    assert preview.definition.inputs[0].content == snapshot.inputs[0].content
    assert preview.definition.selections == (Selection("left-only", ("left",)),)
    assert preview.definition.bindings == (Binding("pair", "PartialPair", (Child("R1", "left"),)),)
    assert preview.definition.metadata == SnapshotMetadata(license_url="https://example.org/license")
    assert preview.definition.imports[0].snapshot_id == snapshot.snapshot_id
    assert "other-project" not in str(preview.definition.to_dict())

    adopted = importer.apply(preview)
    repeated = importer.plan(replace(request, target=adopted), policy=POLICY)
    assert not repeated.changes and not repeated.diagnostics
    assert importer.apply(repeated) == adopted
    (original / "inputs.mona.json").unlink()
    original.rmdir()
    reread = read_snapshot(files.root / files.snapshot)
    assert reread == adopted.snapshot
    assert reread.intent_fingerprint == read_intent(files.root / files.intent).fingerprint
    assert sorted(path.name for path in files.root.iterdir()) == [".mona", files.intent, files.snapshot]
    planner = ResolutionPlanner(_NoDiscovery(), _EmptyStore())
    for operation in (PlanOperation.SYNC, PlanOperation.RESTORE):
        plan = planner.plan(PlanRequest(operation, POLICY, project=transaction.view(files)))
        assert plan.resolved.concrete.inputs == reread.inputs


def test_selecting_mate_later_completes_binding_and_keeps_comparison_base(tmp_path):
    snapshot = definition()
    original, files, transaction, importer = _setup(tmp_path, snapshot)
    source = SnapshotReference(SnapshotOrigin.LOCAL, str(original / "inputs.mona.json"))
    project = importer.apply(importer.plan(
        ImportRequest(source, transaction.view(files), _scope(SelectorKind.SELECTION, "left-only")), policy=POLICY,
    ))
    partial = ThreeWayDiffService().compare(project.snapshot.imports[0], project.snapshot, snapshot)
    assert {change.field: change.disposition for change in partial.changes}["selections"] == "base_missing"
    assert {change.field: change.disposition for change in partial.changes}["bindings"] == "unchanged"
    final = importer.apply(importer.plan(
        ImportRequest(source, project, _scope(SelectorKind.SELECTION, "data")), policy=POLICY,
    ))
    assert final.snapshot.bindings == snapshot.bindings
    assert [item.name for item in final.snapshot.selections] == ["data", "left-only"]
    assert len(final.snapshot.imports) == 1
    assert {item.target_input_id for item in final.snapshot.imports[0].members} == {"left", "right"}
    changes = ThreeWayDiffService().compare(final.snapshot.imports[0], final.snapshot, snapshot).changes
    assert {change.disposition for change in changes} == {"unchanged"}


@pytest.mark.parametrize("destination", ["reads/r1.fq", "READS/R1.FQ/nested", "shared.mona.json/nested"])
def test_placement_conflict_never_stages_a_partial_definition(tmp_path, destination):
    source_snapshot = definition()
    original, files, transaction, importer = _setup(tmp_path, source_snapshot)
    source = SnapshotReference(SnapshotOrigin.LOCAL, str(original))
    adopted = importer.apply(importer.plan(
        ImportRequest(source, transaction.view(files), _scope(SelectorKind.LOGICAL_INPUT, "left")), policy=POLICY,
    ))
    block = importer.plan(
        ImportRequest(source, adopted, _scope(SelectorKind.LOGICAL_INPUT, "right")),
        policy=POLICY, placements={"right": destination},
    )
    assert block.definition is None and block.diagnostics[0].code is ErrorCode.PATH_CONFLICT
    with pytest.raises(OperationError, match="placement"):
        importer.apply(block)
    assert transaction.view(files) == adopted


def test_preview_is_value_copy_and_transaction_rejects_concurrent_edit(tmp_path):
    snapshot = definition()
    original, files, transaction, importer = _setup(tmp_path, snapshot)
    source = SnapshotReference(SnapshotOrigin.LOCAL, str(original))
    initial = transaction.view(files)
    preview = importer.plan(ImportRequest(source, initial), policy=POLICY, placements={"left": "moved/r1.fastq"})
    write_snapshot(original / "inputs.mona.json", definition(r2_path="new/r2.fq"), overwrite=True)
    adopted = importer.apply(preview)
    assert adopted.snapshot.imports[0].snapshot_id == snapshot.snapshot_id
    assert adopted.snapshot.inputs[0].path == "moved/r1.fastq"
    assert adopted.snapshot.inputs[-1].path == "reads/r2.fq"
    assert adopted.snapshot.metadata == snapshot.metadata
    with pytest.raises(OperationError) as failure:
        importer.apply(preview)
    assert failure.value.diagnostic.code is ErrorCode.PROJECT_CHANGED


def test_explicit_empty_selection_is_copied_by_value(tmp_path):
    snapshot = definition()
    snapshot = replace(snapshot, selections=snapshot.selections + (Selection("empty", ()),))
    original, files, transaction, importer = _setup(tmp_path, snapshot)
    source = SnapshotReference(SnapshotOrigin.LOCAL, str(original))
    scope = _scope(SelectorKind.SELECTION, "empty")
    copied = importer.apply(importer.plan(ImportRequest(source, transaction.view(files), scope), policy=POLICY))
    assert copied.snapshot.inputs == ()
    assert copied.snapshot.selections == (Selection("empty", ()),)


def test_apply_comparison_writes_selected_relationships_with_intent_and_preserves_other_fields(tmp_path):
    source_definition = definition()
    original, files, transaction, importer = _setup(tmp_path, source_definition)
    reference = SnapshotReference(SnapshotOrigin.LOCAL, str(original))
    adopted = importer.apply(importer.plan(ImportRequest(reference, transaction.view(files)), policy=POLICY))
    base = adopted.snapshot.imports[0]
    upstream = replace(definition(r2_path="new/location"), selections=(Selection("upstream-group", ("left",)),))
    preview = ThreeWayDiffService().compare(base, adopted.snapshot, upstream)
    result = importer.apply_comparison(adopted, preview, base=base, upstream=upstream, selected=(
        ("left", "selections"),
    ))
    assert result.snapshot.inputs == adopted.snapshot.inputs
    assert result.snapshot.bindings == adopted.snapshot.bindings
    assert result.snapshot.intent_fingerprint == result.intent.fingerprint
    assert read_intent(files.root / files.intent).fingerprint == result.intent.fingerprint
    assert result.snapshot.selections == (
        Selection("data", ("right",)), Selection("left-only", ()),
        Selection("unrelated", ("other",)), Selection("upstream-group", ("left",)),
    )
    assert transaction.view(files) == result


def test_apply_comparison_explicit_restore_of_locally_excluded_occurrence(tmp_path):
    source_definition = definition()
    original, files, transaction, importer = _setup(tmp_path, source_definition)
    reference = SnapshotReference(SnapshotOrigin.LOCAL, str(original))
    chosen = _scope(SelectorKind.SELECTION, "unrelated")
    adopted = importer.apply(importer.plan(ImportRequest(reference, transaction.view(files), chosen), policy=POLICY))
    base = adopted.snapshot.imports[0]
    removed = replace(source_definition, inputs=tuple(item for item in source_definition.inputs if item.id != "other"),
                      requests=(replace(source_definition.requests[0], members=("left", "right")),),
                      selections=tuple(item for item in source_definition.selections if item.name != "unrelated"))
    diff = ThreeWayDiffService()
    deleted = importer.apply_comparison(adopted, diff.compare(base, adopted.snapshot, removed), base=base,
                                        upstream=removed, selected=(("other", "membership"),))
    assert not deleted.snapshot.inputs and not deleted.snapshot.imports
    report = diff.compare(base, deleted.snapshot, source_definition)
    restored = importer.apply_comparison(deleted, report, base=base, upstream=source_definition,
                                         selected=(("other", "membership"),))
    assert restored.snapshot == adopted.snapshot
    assert transaction.view(files) == restored



def test_import_apply_rechecks_destination_occupied_after_preview(tmp_path):
    original, files, transaction, importer = _setup(tmp_path, definition())
    source = SnapshotReference(SnapshotOrigin.LOCAL, str(original))
    target = transaction.view(files)
    scope = _scope(SelectorKind.LOGICAL_INPUT, "left")
    plan = importer.plan(ImportRequest(source, target, scope), policy=POLICY)
    assert not plan.diagnostics
    destination = files.root / "reads/r1.fq"
    destination.parent.mkdir()
    destination.write_bytes(b"unrelated")
    with pytest.raises(OperationError) as blocked:
        importer.apply(plan)
    assert blocked.value.diagnostic.code is ErrorCode.PATH_CONFLICT
    assert destination.read_bytes() == b"unrelated"
    assert transaction.view(files) == target
