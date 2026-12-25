import hashlib
from dataclasses import replace
from typing import get_type_hints
from unittest.mock import create_autospec

import pytest

from mona.contracts import resolution, sources, storage
from mona.contracts.cli import (
    CliEnvelope,
    Operation,
    OperationStatus,
    dumps_envelope,
    loads_envelope,
)
from mona.contracts.common import (
    Completeness,
    CompletenessStatus,
    ExecutionPolicy,
    InputScope,
    InputSet,
    ProjectFiles,
    ProjectRevision,
    Selector,
    SelectorKind,
)
from mona.contracts.diagnostics import Diagnostic
from mona.core.canonical import ValidationError, digest
from mona.core.intent import Intent, Request
from mona.core.models import Content, LogicalInput, Source
from mona.core.snapshot import RequestResolution, Snapshot


@pytest.mark.parametrize("port", [
    storage.Storage, storage.Cache, storage.SharedPool, storage.SharedPoolAdmin,
    storage.Materializer, storage.Transfer, storage.Workspace, storage.ProjectTransaction,
    storage.ProjectWriteSession, storage.TransferBudget, storage.TransferReservation,
    sources.Provider, sources.ProviderRegistry, sources.AdoptionAdapter,
    sources.AdoptionEngine, resolution.DiffEngine,
    resolution.Planner, resolution.Approval, resolution.PendingController,
    resolution.SnapshotImporter, resolution.ThreeWayDiff, resolution.Publisher,
    resolution.PublicVerifier, resolution.Sync,
])
def test_every_port_resolves_its_parameter_and_return_types(port):
    for name, item in vars(port).items():
        if name.startswith("_"):
            continue
        if isinstance(item, property):
            item = item.fget
        assert "return" in get_type_hints(item)


def test_execution_policy_and_scope_are_explicit():
    offline = ExecutionPolicy(offline=True, allow_download=True, use_private_cache=False)
    assert not offline.network_allowed
    assert not offline.body_download_allowed
    assert not offline.cache_write_allowed
    assert ExecutionPolicy(allow_download=False).network_allowed
    assert not ExecutionPolicy(allow_download=False).body_download_allowed
    assert InputScope() != InputScope(all_inputs=False)
    a, b = Selector(SelectorKind.RUN, "SRR1"), Selector(SelectorKind.RUN, "SRR2")
    assert InputScope(False, (a, b)) == InputScope(False, (b, a))
    with pytest.raises(ValidationError, match="Duplicate"):
        InputScope(False, (a, a))
    with pytest.raises(ValidationError):
        ExecutionPolicy(max_download_bytes=True)
    with pytest.raises(ValidationError):
        ExecutionPolicy(concurrency=0)


def test_plan_identity_is_order_invariant_and_binds_each_input_and_path(tmp_path):
    source = Source("url", url="https://downloads.example.org/a")
    mirror = Source("url", url="https://mirror.example.org/a")
    a = resolution.PlannedInput("a", "reads", (source, mirror), "data/a", resolution.ContentTransition.PIN)
    b = resolution.PlannedInput("b", "reads", (source,), "data/b", resolution.ContentTransition.PIN)
    scope = resolution.WriteScope(tmp_path, ("data/a", "data/b"))
    semantics = resolution.PlanSemantics(
        resolution.PlanOperation.SYNC, InputScope(), digest("intent", {}), None, None, (a, b),
        write_scopes=(scope,),
    )
    reordered = replace(semantics, inputs=(b, replace(a, sources=(mirror, source))))
    assert semantics.id == reordered.id
    assert semantics.id != replace(semantics, inputs=(replace(a, path="data/other"), b)).id
    assert semantics.id != replace(semantics, inputs=(replace(a, logical_input_id="new"), b)).id
    assert semantics.id != replace(semantics, write_scopes=(replace(scope, recursive=True),)).id
    assert semantics.id != replace(semantics, intent_fingerprint=digest("intent", {"changed": True})).id
    with pytest.raises(ValidationError, match="Duplicate"):
        replace(semantics, inputs=(a, a))


def test_contract_flow_provider_evidence_to_transfer_plan_and_cli(tmp_path):
    policy = ExecutionPolicy(max_download_bytes=32)
    path = "data/a"
    source = Source("url", url="https://downloads.example.org/a")
    request = Request("reads", "url", url=source.url)
    intent = Intent(requests=(request,))
    measured = Content.from_bytes(b"a")
    checksum = sources.ChecksumEvidence("sha256", measured.sha256, sources.EvidenceBasis.CURRENT_UPSTREAM)
    evidence = sources.DistributionEvidence(size=1, checksums=(checksum,))
    distribution = sources.Distribution(source, evidence=evidence, suggested_path=path)

    provider = create_autospec(sources.Provider, instance=True, spec_set=True)
    provider.resolve.return_value = sources.DistributionSet(
        request.key, sources.ResolutionStatus.COMPLETE, (distribution,),
    )
    locator = sources.TransportLocation("https://downloads.example.org/a?token=transient")
    provider.locate.return_value = (locator,)
    store = create_autospec(storage.Storage, instance=True, spec_set=True)
    store.find.return_value = (storage.StoreLookup("a", ()),)
    transfer = create_autospec(storage.Transfer, instance=True, spec_set=True)
    transfer.acquire.return_value = (
        storage.TransferResult("a", source, storage.TransferStatus.COMPLETE, 1, measured),
    )
    budget = create_autospec(storage.TransferBudget, instance=True, spec_set=True)

    distribution_set = provider.resolve(request, policy=policy)
    member, = distribution_set.distributions
    lookup, = store.find((storage.StoreQuery("a", source=member.source, evidence=member.evidence),), policy=policy)
    assert lookup.locations == ()
    transfer_request = storage.TransferRequest(
        lookup.key, member.source, provider.locate(member.source, policy=policy),
        staging_path=tmp_path / "staging", evidence=member.evidence,
    )
    outcome, = transfer.acquire((transfer_request,), policy=policy, budget=budget)
    assert outcome.content == measured

    prior_bytes = hashlib.sha256(b"previous").hexdigest()
    files = ProjectFiles(tmp_path)
    project = resolution.ProjectView(files, ProjectRevision(prior_bytes, None, None), intent=intent)
    request_link = RequestResolution(request.key, request.fingerprint, ("a",))
    inputs = InputSet((LogicalInput("a", path, (source,), outcome.content),))
    snapshot = Snapshot(inputs.inputs, (request_link,), intent.fingerprint)
    selected = resolution.ResolvedInputs(inputs, (request_link,), (distribution_set,))
    plan_args = resolution.PlanRequest(resolution.PlanOperation.SYNC, policy, project=project)
    semantics = resolution.PlanSemantics(
        plan_args.operation, plan_args.scope, intent.fingerprint, None, None,
        (resolution.PlannedInput("a", request.key, (source,), path, resolution.ContentTransition.PIN, expected=measured),),
        write_scopes=(resolution.WriteScope(tmp_path, (path,)),), requests=(request_link,),
    )
    planner = create_autospec(resolution.Planner, instance=True, spec_set=True)
    planner.plan.return_value = resolution.Plan(
        plan_args, semantics, selected, resolution.PlanTotals(logical_inputs=1, new_download_bytes=1)
    )
    prepared = planner.plan(plan_args)
    assert prepared.resolved.concrete.inputs == snapshot.inputs
    assert replace(prepared, totals=replace(prepared.totals, new_download_bytes=0)).semantics.id == semantics.id

    sync = create_autospec(resolution.Sync, instance=True, spec_set=True)
    sync.execute.return_value = resolution.SyncResult(
        Completeness(snapshot=CompletenessStatus.COMPLETE),
        project=replace(project, snapshot=snapshot),
        received_bytes=outcome.received_bytes,
    )
    result = sync.execute(prepared)
    assert result.completeness.workspace is CompletenessStatus.UNKNOWN

    output = dumps_envelope(CliEnvelope(Operation.SYNC, OperationStatus.SUCCESS, {
        "snapshot_id": result.project.snapshot.snapshot_id,
        "received_bytes": result.received_bytes,
        "workspace_complete": None,
    }))
    assert loads_envelope(output).summary["received_bytes"] == 1
    assert "transient" not in repr(transfer_request)
    assert "transient" not in output


def test_transaction_and_transfer_reject_conflicting_state(tmp_path):
    with pytest.raises(ValidationError):
        storage.TransferResult("item", Source("local"), storage.TransferStatus.COMPLETE, 0)
    with pytest.raises(ValidationError):
        resolution.WriteScope(tmp_path, ("../outside",))
    with pytest.raises(ValidationError):
        ProjectFiles(tmp_path, intent="subdir/mona.toml")
    with pytest.raises(ValidationError):
        ProjectRevision("not-a-digest", None, None)


def test_project_paths_protect_custom_metadata_and_approved_capacity(tmp_path):
    files = ProjectFiles(tmp_path, snapshot="custom.mona.json")
    for invalid in (
        resolution.WriteScope(tmp_path, ("custom.mona.json",)),
        resolution.WriteScope(tmp_path, ("CUSTOM.mona.json",)),
        resolution.WriteScope(tmp_path / "custom.mona.json", ("subfile",)),
        resolution.WriteScope(tmp_path.parent, (tmp_path.name,), recursive=True),
    ):
        with pytest.raises(ValidationError, match="overlaps project metadata"):
            files.validate_write_scopes((invalid,))

    valid = resolution.WriteScope(tmp_path, ("data/a.fastq",))
    files.validate_write_scopes((valid,))
    constraints = storage.PlacementConstraints((valid,), max_additional_storage_bytes=0)
    assert constraints.permits(tmp_path / "data" / "a.fastq")
    assert not constraints.permits(tmp_path / "data" / "another.fastq")
    assert constraints.max_additional_storage_bytes == 0

    for reserved in ("mona.lock", ".mona/index", "data/.git/objects"):
        with pytest.raises(ValidationError, match="reserved"):
            resolution.WriteScope(tmp_path, (reserved,))
    with pytest.raises(ValidationError):
        ProjectFiles(tmp_path, intent=".mona")
    with pytest.raises(ValidationError):
        ProjectFiles(tmp_path, intent="CUSTOM.mona.json", snapshot="custom.mona.json")
    with pytest.raises(ValidationError):
        ProjectFiles(tmp_path, snapshot="mona.pending.json", pending="backup.mona.pending.json")
    with pytest.raises(ValidationError):
        ProjectFiles(tmp_path, intent=".mona-stage-any")


def test_strict_approval_binds_pending_progress():
    pending_id = digest("pending", {"adopted": ["a"]})
    record_id = digest("pending-record", {"pins": []})
    semantics = resolution.PlanSemantics(
        resolution.PlanOperation.SYNC, InputScope(), None, None, pending_id, (),
        pending_record_id=record_id,
    )
    changed = replace(semantics, pending_record_id=digest("pending-record", {"pins": ["a"]}))
    assert semantics.pending_id == changed.pending_id
    assert semantics.id != changed.id
    with pytest.raises(ValidationError, match="supplied together"):
        replace(semantics, pending_record_id=None)


def test_materialization_targets_use_core_reserved_path_rules():
    with pytest.raises(ValidationError):
        resolution.PlannedInput("a", "reads", (Source("local"),), ".mona/a", resolution.ContentTransition.PIN)


def test_plan_binds_resolved_request_links_target_and_role(tmp_path):
    item = LogicalInput("a", "data/a", (Source("local"),), role="R1")
    mapping = RequestResolution("reads", digest("request", {"input": "a"}), ("a",))
    other_link = RequestResolution("view", digest("request", {"selected": True}), ("a",))
    request = resolution.PlanRequest(resolution.PlanOperation.MATERIALIZE, target=tmp_path)
    entry = resolution.PlannedInput(
        "a", "reads", item.sources, item.path, resolution.ContentTransition.PIN, role=item.role,
    )
    semantics = resolution.PlanSemantics(
        request.operation, request.scope, None, None, None, (entry,),
        requests=(mapping, other_link), target=tmp_path,
    )
    chosen = resolution.ResolvedInputs(InputSet((item,)), (mapping, other_link))
    result = resolution.Plan(request, semantics, chosen, resolution.PlanTotals())
    changed_links = replace(semantics, requests=(mapping,))
    assert changed_links.id != result.semantics.id
    with pytest.raises(ValidationError, match="request mappings"):
        replace(result, semantics=changed_links)
    with pytest.raises(ValidationError, match="concrete input"):
        replace(result, semantics=replace(semantics, inputs=(replace(entry, role="R2"),)))
    with pytest.raises(ValidationError, match="operation request"):
        replace(result, request=replace(request, target=tmp_path / "elsewhere"))


def test_recursive_materialization_scope_preserves_reserved_descendants(tmp_path):
    scope = resolution.WriteScope(tmp_path, ("data",), recursive=True)
    assert scope.permits(tmp_path / "data" / "a.fastq")
    assert not scope.permits(tmp_path / "data" / ".git" / "refs")
    assert not scope.permits(tmp_path / "other")


def test_source_checksum_dto_matches_core_and_unknown_provider_is_machine_readable():
    from mona.contracts.diagnostics import ErrorCode, OperationError
    from mona.core.models import CHECKSUM_LENGTHS

    for algorithm, width in CHECKSUM_LENGTHS.items():
        value = "0" * width
        assert sources.ChecksumEvidence(
            algorithm, value, sources.EvidenceBasis.CURRENT_UPSTREAM,
        ).checksum == Source("ena", "ERR1", "fastq", "reads", checksums={algorithm: value}).checksums[algorithm]
    candidate = Source("futurearchive", "ACCESSION", "distribution", "reads")
    assert Source.from_dict(candidate.to_dict()) == candidate
    registry = create_autospec(sources.ProviderRegistry, instance=True, spec_set=True)
    registry.get.side_effect = OperationError(
        Diagnostic(ErrorCode.UNSUPPORTED_PROVIDER, "No installed implementation for source provider"),
    )
    with pytest.raises(OperationError) as error:
        registry.get(candidate.provider)
    assert error.value.diagnostic.code.value == "unsupported_provider"
