from __future__ import annotations

import json
from dataclasses import replace

import pytest

from mona.contracts.common import (
    InputScope,
    ProjectFiles,
    Selector,
    SelectorKind,
    WriteScope,
)
from mona.contracts.diagnostics import Diagnostic, ErrorCode, OperationError
from mona.contracts.storage import (
    MaterializationPlan,
    MaterializationResult,
    Materializer,
    Placement,
    PlacementAction,
    PlacementConstraints,
    PlacementMode,
)
from mona.core.binding import Binding, Child
from mona.core.intent import Intent, Request, write_intent
from mona.core.models import Content, LogicalInput, Selection, Source
from mona.core.pending import PendingResolution
from mona.core.snapshot import RequestResolution, Snapshot, read_snapshot
from mona.core.state import PlacementMethod
from mona.resolution.capture import AnalysisCapture
from mona.resolution.export import NormalizedListing


class FileMaterializer:
    """Strict filesystem double with isolated pinned bytes and injectable failure."""

    def __init__(self, payloads, *, fail=False):
        self.contents = {Content.from_bytes(data): data for data in payloads}
        self.fail = fail
        self.requests = []
        self.constraints = []
        self.calls = 0

    @staticmethod
    def _unrelated(request):
        if not request.target.exists():
            return False
        expected = {item.path for item in request.inputs.inputs}
        for path in request.target.rglob("*"):
            relative = path.relative_to(request.target).as_posix()
            if path.is_symlink() or (
                relative not in expected and not (path.is_dir() and any(name.startswith(relative + "/") for name in expected))
            ):
                return True
        return False

    def plan(self, request, *, policy):
        assert request.mode is PlacementMode.STRICT and request.restore_released
        for item in request.inputs.inputs:
            assert request.write_scope.permits(request.target / item.path)
        self.requests.append(request)
        if self._unrelated(request):
            diagnostic = Diagnostic(ErrorCode.PATH_CONFLICT, "Unrelated files are present in an exact target.")
            return MaterializationPlan(request, (), (diagnostic,))
        placements = []
        for item in request.inputs.inputs:
            dest = request.target / item.path
            found = dest.exists()
            same = found and dest.is_file() and Content.from_bytes(dest.read_bytes()) == item.content
            if found and not same:
                action = PlacementAction.CONFLICT
            elif same:
                action = PlacementAction.KEEP
            elif item.content in self.contents:
                action = PlacementAction.INSTALL
            else:
                action = PlacementAction.UNAVAILABLE
            placements.append(Placement(
                item.id, item.path, action, PlacementMethod.EXISTING if same else PlacementMethod.COPY, item.content,
            ))
        return MaterializationPlan(request, tuple(placements))

    def materialize(self, plan, *, policy, constraints):
        self.constraints.append(constraints)
        self.calls += 1
        if self.fail or self._unrelated(plan.request):
            return MaterializationResult((), False, (
                Diagnostic(ErrorCode.CONTENT_MISSING, "The exact placement failed."),
            ))
        for row in plan.placements:
            assert constraints.permits(plan.request.target / row.path)
            if row.action is PlacementAction.INSTALL:
                content = self.contents[row.content]
                assert Content.from_bytes(content) == row.content
        plan.request.target.mkdir(parents=True, exist_ok=True)
        for row in plan.placements:
            if row.action is PlacementAction.INSTALL:
                path = plan.request.target / row.path
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("xb") as file:
                    file.write(self.contents[row.content])
        return MaterializationResult(plan.placements, True)


def _reference_source(assembly):
    return Source("ensembl", assembly, "fasta", "genome.fa", metadata={"assembly": assembly})


def _analysis_snapshot(payloads, *, assembly="GRC1"):
    req = Request("reads", "local", path="reads/A.fq")
    reference_request = Request("reference", "ensembl", accession=assembly)
    intent = Intent((req, reference_request))
    items = [
        LogicalInput(id_, f"reads/{id_}.fq", (Source("local"),), Content.from_bytes(data))
        for id_, data in payloads.items() if id_ != "ref"
    ]
    requests = [RequestResolution(req.key, req.fingerprint, tuple(item.id for item in items))]
    bindings = ()
    if "ref" in payloads:
        items.append(LogicalInput(
            "ref", "reference/genome.fa", (_reference_source(assembly),), Content.from_bytes(payloads["ref"]),
        ))
        requests.append(RequestResolution(reference_request.key, reference_request.fingerprint, ("ref",)))
        bindings = (Binding("reference-set", "ReferenceSet", (Child("genome", "ref"),)),)
    selections = (Selection("pilot", tuple(item.id for item in items if item.id != "B")),)
    return Snapshot(tuple(items), tuple(requests), intent.fingerprint, selections, bindings), intent


def _files(directory):
    return {
        path.relative_to(directory).as_posix(): path.read_bytes()
        for path in directory.rglob("*") if path.is_file()
    }


def _list_input_ids(result):
    listing = json.loads(result.listing_path.read_bytes())
    return {row["logical_input_id"] for row in listing["tables"]["inputs"]}


def test_at31_capture_projects_one_set_for_snapshot_tables_and_exact_directory(tmp_path):
    tmp_path = tmp_path.resolve()
    source, _ = _analysis_snapshot({"A": b"A", "B": b"B", "C": b"C"})
    source = replace(source, bindings=(Binding("pair", "Pair", (Child("R1", "A"), Child("R2", "B"))),))
    original = tmp_path / "original"
    (original / "reads").mkdir(parents=True)
    for id_ in ("A", "B", "C"):
        (original / "reads" / f"{id_}.fq").write_bytes(id_.encode())
    adapter = FileMaterializer([b"A", b"B", b"C"])
    assert isinstance(adapter, Materializer)

    scope = InputScope(exclude=(Selector(SelectorKind.LOGICAL_INPUT, "B"),))
    target = tmp_path / "result" / "analysis"
    path = tmp_path / "result" / "pilot.mona.json"
    result = AnalysisCapture(adapter).capture(source, snapshot_path=path, target=target, scope=scope)
    assert _files(original) == {"reads/A.fq": b"A", "reads/B.fq": b"B", "reads/C.fq": b"C"}
    assert _files(target) == {"reads/A.fq": b"A", "reads/C.fq": b"C"}
    assert read_snapshot(path) == result.snapshot
    assert {item.id for item in result.snapshot.inputs} == _list_input_ids(result) == {"A", "C"}
    assert result.snapshot.bindings == (Binding("pair", "PartialPair", (Child("R1", "A"),)),)
    assert NormalizedListing.from_tsv({path.name: path.read_bytes() for path in result.tsv_paths}) == result.listing
    assert adapter.requests[0].inputs.bindings == result.snapshot.bindings
    assert adapter.requests[0].inputs.selections == result.snapshot.selections


def test_at32_old_reference_versions_and_input_sets_restore_independently_after_intent_change(tmp_path):
    tmp_path = tmp_path.resolve()
    old_payloads = {"A": b"A", "B": b"B", "ref": b"genome v1"}
    new_payloads = {"A": b"A", "C": b"C", "ref": b"genome v2"}
    old, old_intent = _analysis_snapshot(old_payloads)
    new, new_intent = _analysis_snapshot(new_payloads, assembly="GRC2")
    files = ProjectFiles(tmp_path)
    intent_path = tmp_path / files.intent
    write_intent(intent_path, old_intent)
    adapter = FileMaterializer([*old_payloads.values(), *new_payloads.values()])
    capture = AnalysisCapture(adapter)
    old_path = tmp_path / "results" / "old.mona.json"
    new_path = tmp_path / "results" / "new.mona.json"
    capture.capture(old, snapshot_path=old_path, target=tmp_path / "old-data", project=files)
    saved_old = old_path.read_bytes()
    write_intent(intent_path, new_intent, overwrite=True)
    capture.capture(new, snapshot_path=new_path, target=tmp_path / "new-data", project=files)
    assert old_path.read_bytes() == saved_old
    saved_new = new_path.read_bytes()
    write_intent(intent_path, Intent((Request("replacement", "local", path="different.fq"),)), overwrite=True)

    # A different Materializer instance provides no previous Workspace or project
    # state. Only immutable portable definitions and verified bytes are needed.
    relocated = AnalysisCapture(FileMaterializer([*old_payloads.values(), *new_payloads.values()]))
    before = relocated.capture(
        read_snapshot(old_path), snapshot_path=tmp_path / "restore" / "old.mona.json", target=tmp_path / "restore-old",
    )
    after = relocated.capture(
        read_snapshot(new_path), snapshot_path=tmp_path / "restore" / "new.mona.json", target=tmp_path / "restore-new",
    )
    assert _files(tmp_path / "restore-old") == {
        "reads/A.fq": b"A", "reads/B.fq": b"B", "reference/genome.fa": b"genome v1",
    }
    assert _files(tmp_path / "restore-new") == {
        "reads/A.fq": b"A", "reads/C.fq": b"C", "reference/genome.fa": b"genome v2",
    }
    assert _list_input_ids(before) == {"A", "B", "ref"}
    assert _list_input_ids(after) == {"A", "C", "ref"}
    assert before.snapshot.snapshot_id == old.snapshot_id != after.snapshot.snapshot_id == new.snapshot_id
    assert before.snapshot.dataset_id != after.snapshot.dataset_id
    assert before.snapshot_path.read_bytes() == saved_old
    assert after.snapshot_path.read_bytes() == saved_new


def test_exact_capture_leaves_foreign_files_and_publishes_nothing_after_incomplete_placement(tmp_path):
    tmp_path = tmp_path.resolve()
    snapshot, _ = _analysis_snapshot({"A": b"A"})
    target, path = tmp_path / "target", tmp_path / "out" / "inputs.mona.json"
    target.mkdir()
    foreign = target / "foreign"
    foreign.write_bytes(b"foreign")
    adapter = FileMaterializer([b"A"])
    with pytest.raises(OperationError) as blocked:
        AnalysisCapture(adapter).capture(snapshot, snapshot_path=path, target=target)
    assert blocked.value.diagnostic.code is ErrorCode.PATH_CONFLICT
    assert _files(target) == {"foreign": b"foreign"}
    assert adapter.calls == 0
    assert not path.parent.exists()
    failure = FileMaterializer([b"A"], fail=True)
    with pytest.raises(OperationError) as incomplete:
        AnalysisCapture(failure).capture(snapshot, snapshot_path=path, target=tmp_path / "empty-target")
    assert incomplete.value.diagnostic.code is ErrorCode.CONTENT_MISSING
    assert failure.calls == 1
    assert not path.parent.exists()


def test_capture_does_not_overwrite_artifacts_or_accept_unsafe_scopes(tmp_path):
    tmp_path = tmp_path.resolve()
    snapshot, _ = _analysis_snapshot({"A": b"A"})
    project = ProjectFiles(tmp_path, snapshot="existing.mona.json")
    target = tmp_path / "analysis"
    adapter = FileMaterializer([b"A"])
    service = AnalysisCapture(adapter)
    for out, destination in (
        (tmp_path / "EXISTING.mona.json", target), (target / "result.mona.json", target),
        (tmp_path / "results" / "result.mona.json", tmp_path / ".mona" / "data"),
    ):
        with pytest.raises(OperationError) as conflict:
            service.capture(snapshot, snapshot_path=out, target=destination, project=project)
        assert conflict.value.diagnostic.code is ErrorCode.PATH_CONFLICT
    output = tmp_path / "results" / "result.mona.json"
    aliased = tmp_path / "symlink"
    aliased.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(OperationError) as invalid_path:
        service.capture(snapshot, snapshot_path=aliased / "result.mona.json", target=target)
    assert invalid_path.value.diagnostic.code is ErrorCode.INVALID_PATH
    with pytest.raises(OperationError) as denied:
        service.capture(
            snapshot, snapshot_path=output, target=target,
            constraints=PlacementConstraints((WriteScope(target, ("reads/B.fq",)),)),
        )
    assert denied.value.diagnostic.code is ErrorCode.PATH_CONFLICT
    assert adapter.requests == []

    limits = PlacementConstraints((WriteScope(target, ("reads/A.fq",)),), 1, 1)
    saved = service.capture(snapshot, snapshot_path=output, target=target, constraints=limits)
    assert adapter.constraints == [limits]
    with pytest.raises(OperationError) as collision:
        service.capture(snapshot, snapshot_path=output, target=tmp_path / "other")
    assert collision.value.diagnostic.code is ErrorCode.PATH_CONFLICT
    assert read_snapshot(output) == saved.snapshot
    assert not (tmp_path / "other").exists()


def test_capture_checks_pins_before_materialization(tmp_path):
    tmp_path = tmp_path.resolve()
    snapshot, _ = _analysis_snapshot({"A": b"A", "B": b"B"})
    pending = PendingResolution(
        (snapshot.inputs[0], replace(snapshot.inputs[1], content=None)),
        snapshot.requests, snapshot.intent_fingerprint, selections=snapshot.selections,
    )
    target, output = tmp_path / "data", tmp_path / "inputs.mona.json"
    adapter = FileMaterializer([b"A", b"B"])
    capture = AnalysisCapture(adapter)
    with pytest.raises(OperationError) as unpinned:
        capture.capture(pending, snapshot_path=output, target=target)
    assert unpinned.value.diagnostic.code is ErrorCode.UNPINNED_INPUT
    assert adapter.requests == []
    saved = capture.capture(
        pending, snapshot_path=output, target=target,
        scope=InputScope(False, (Selector(SelectorKind.LOGICAL_INPUT, "A"),)),
    )
    assert _list_input_ids(saved) == {"A"}


def test_capture_rejects_success_result_which_omits_a_planned_input(tmp_path):
    tmp_path = tmp_path.resolve()
    snapshot, _ = _analysis_snapshot({"A": b"A", "B": b"B"})

    class InconsistentMaterializer(FileMaterializer):
        def materialize(self, plan, *, policy, constraints):
            result = super().materialize(plan, policy=policy, constraints=constraints)
            return replace(result, placements=result.placements[:-1])

    output = tmp_path / "capture" / "result.mona.json"
    with pytest.raises(OperationError) as mismatch:
        AnalysisCapture(InconsistentMaterializer([b"A", b"B"])).capture(
            snapshot, snapshot_path=output, target=tmp_path / "strict",
        )
    assert mismatch.value.diagnostic.code is ErrorCode.RESOLUTION_INCOMPLETE
    assert not output.parent.exists()
