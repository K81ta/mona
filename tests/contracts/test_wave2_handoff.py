"""Exercise the staged acquisition handoffs through shared Wave 2 signatures."""

from dataclasses import replace
from hashlib import sha256
from unittest.mock import create_autospec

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
    WritePurpose,
    WriteScope,
)
from mona.core.binding import project_bindings
from mona.core.intent import (
    Intent,
    IntentBinding,
    IntentChild,
    IntentSelection,
    Request,
    write_intent,
)
from mona.core.models import (
    Content,
    LogicalInput,
    LogicalInputOrigin,
    Source,
    initial_logical_input_id,
)
from mona.core.pending import PendingResolution
from mona.core.snapshot import RequestResolution
from mona.core.state import PlacementMethod
from mona.resolution.pending import PendingController, load_project
from mona.storage.journal import ProjectJournal


def test_staged_pair_handoff_from_provider_to_approved_exact_placement(tmp_path):
    request = Request(
        "reads", "ena", accession="ERR1", distribution="ena_fastq", placement="data"
    )
    draft = Intent(
        (request,),
        (IntentSelection("pilot", ("request:reads#a.fq",)),),
        (
            IntentBinding(
                "pair",
                "Pair",
                (
                    IntentChild("R1", "request:reads#a.fq"),
                    IntentChild("R2", "request:reads#b.fq"),
                ),
            ),
        ),
    )
    policy = ExecutionPolicy(max_download_bytes=1)
    provider = create_autospec(sources.Provider, instance=True, spec_set=True)
    provider.resolve.return_value = sources.DistributionSet(
        request.key,
        sources.ResolutionStatus.COMPLETE,
        tuple(
            sources.Distribution(
                Source("ena", "ERR1", "ena_fastq", member),
                sources.DistributionEvidence(size=1),
                suggested_path=f"data/{member}",
                reads=sources.ReadRelation(
                    run="ERR1", role=role, basis=sources.RelationBasis.ARCHIVE_METADATA
                ),
            )
            for member, role in (
                ("a.fq", sources.ReadRole.R1),
                ("b.fq", sources.ReadRole.R2),
            )
        ),
    )
    distribution_set = provider.resolve(request, policy=policy)
    concrete = tuple(
        LogicalInput(
            initial_logical_input_id(
                LogicalInputOrigin(request.key, item.source, item.suggested_path)
            ),
            item.suggested_path,
            (item.source,),
            role=item.reads.role.value,
        )
        for item in distribution_set.distributions
    )
    first, second = concrete
    request_map = RequestResolution(
        request.key, request.fingerprint, (first.id, second.id)
    )
    selections, bindings = draft.resolve_relationships({request.key: concrete})

    files = ProjectFiles(tmp_path)
    write_intent(tmp_path / files.intent, draft)
    transaction = ProjectJournal()
    PendingController(transaction).adopt(
        load_project(files, transaction),
        PendingResolution(
            concrete,
            (request_map,),
            draft.fingerprint,
            selections=selections,
            bindings=bindings,
        )
    )
    adopted = load_project(files, transaction)
    assert adopted.intent.pending_record_id == adopted.pending.record_id
    revision = ProjectRevision(
        sha256((tmp_path / files.intent).read_bytes()).hexdigest(),
        None,
        sha256((tmp_path / files.pending).read_bytes()).hexdigest(),
    )
    project = resolution.ProjectView(
        files, revision, intent=adopted.intent, pending=adopted.pending
    )

    # Prepare a strict trial covering the first read, while preserving the adopted pair.
    trial_ids = {first.id}
    trial_forest = project_bindings(bindings, concrete, trial_ids)
    trial = InputSet((first,), selections, trial_forest)
    target = tmp_path / "trial"
    destination = storage.MaterializationRequest(
        trial, target, mode=storage.PlacementMode.STRICT, project=files
    )
    staging_scope = WriteScope(
        tmp_path / ".mona", ("download",), purpose=WritePurpose.STAGING
    )
    metadata_scope = WriteScope(
        tmp_path, (files.intent, files.pending), purpose=WritePurpose.PROJECT_METADATA
    )
    scope = InputScope(False, (Selector(SelectorKind.SELECTION, "pilot"),))
    plan_request = resolution.PlanRequest(
        resolution.PlanOperation.SYNC, policy, scope, project=project, target=target
    )
    semantics = resolution.PlanSemantics(
        plan_request.operation,
        scope,
        adopted.intent.fingerprint,
        None,
        adopted.pending.pending_id,
        (
            resolution.PlannedInput(
                first.id,
                request.key,
                first.sources,
                first.path,
                resolution.ContentTransition.PIN,
                role=first.role,
            ),
        ),
        pending_record_id=adopted.pending.record_id,
        bindings=trial_forest,
        selections=selections,
        write_scopes=(destination.write_scope, staging_scope, metadata_scope),
        requests=(request_map,),
        target=target,
    )
    plan = resolution.Plan(
        plan_request,
        semantics,
        resolution.ResolvedInputs(trial, (request_map,), (distribution_set,)),
        resolution.PlanTotals(
            logical_inputs=1,
            new_download_bytes=1,
            additional_storage_bytes=1,
            temporary_bytes=1,
        ),
    )
    limits = resolution.ApprovalLimits(
        max_download_bytes=1, max_additional_storage_bytes=1, max_temporary_bytes=1
    )
    approval_port = create_autospec(resolution.Approval, instance=True, spec_set=True)
    approval_port.issue.return_value = resolution.ApprovedPlan(semantics.id, limits)
    approval_port.validate.return_value = resolution.ApprovalResult(True)
    approved = approval_port.issue(plan, limits=limits)
    assert approved.semantics_id == plan.semantics.id
    assert approval_port.validate(approved, current=plan).allowed
    assert (
        approved.semantics_id
        != replace(semantics, pending_record_id=None, pending_id=None).id
    )

    member = distribution_set.distributions[0]
    locator = sources.TransportLocation(
        "https://download.example.org/a.fq?token=transient"
    )
    provider.locate.return_value = (locator,)
    transfer = create_autospec(storage.Transfer, instance=True, spec_set=True)
    budget = create_autospec(storage.TransferBudget, instance=True, spec_set=True)
    transfer.acquire.return_value = (
        storage.TransferResult(
            first.id,
            member.source,
            storage.TransferStatus.COMPLETE,
            1,
            Content.from_bytes(b"A"),
        ),
    )
    transfer_args = storage.TransferRequest(
        first.id,
        member.source,
        provider.locate(member.source, policy=policy),
        staging_scope.root / staging_scope.paths[0],
        evidence=member.evidence,
    )
    (outcome,) = transfer.acquire((transfer_args,), policy=policy, budget=budget)
    assert adopted.pending.record_id == semantics.pending_record_id
    pinned = PendingController(transaction).pin(
        adopted, (resolution.ContentPin(outcome.key, outcome.content),),
    ).pending
    frozen = pinned.partial_snapshot(trial_ids)
    assert pinned.unpinned == (second.id,)
    assert frozen.bindings == trial_forest and frozen.bindings[0].kind == "PartialPair"
    assert frozen.requests == (replace(request_map, members=(first.id,)),)

    ready = replace(
        destination,
        inputs=InputSet(frozen.inputs, frozen.selections, frozen.bindings),
        snapshot_id=frozen.snapshot_id,
    )
    limits = approved.limits
    constraints = storage.PlacementConstraints(
        semantics.write_scopes,
        limits.max_additional_storage_bytes,
        limits.max_temporary_bytes,
    )
    assert constraints.permits(target / first.path)
    assert not constraints.permits(target / second.path)
    assert ready.write_scope == destination.write_scope
    item = storage.Placement(
        first.id,
        first.path,
        storage.PlacementAction.INSTALL,
        PlacementMethod.COPY,
        outcome.content,
        additional_bytes=1,
    )
    materializer = create_autospec(storage.Materializer, instance=True, spec_set=True)
    materializer.plan.return_value = storage.MaterializationPlan(ready, (item,))
    materializer.materialize.return_value = storage.MaterializationResult(
        (item,), complete=True
    )
    placement = materializer.materialize(
        materializer.plan(ready, policy=policy), policy=policy, constraints=constraints
    )

    completed = Completeness(
        selection=CompletenessStatus.COMPLETE,
        snapshot=CompletenessStatus.INCOMPLETE,
        workspace=CompletenessStatus.COMPLETE
        if placement.complete
        else CompletenessStatus.INCOMPLETE,
    )
    output = dumps_envelope(
        CliEnvelope(
            Operation.SYNC,
            OperationStatus.PARTIAL,
            {
                "selected": len(pinned.inputs),
                "pinned": len(frozen.inputs),
                "materialized": len(placement.placements),
                "snapshot_completeness": completed.snapshot.value,
                "workspace_completeness": completed.workspace.value,
                "trial_snapshot_id": frozen.snapshot_id,
            },
        )
    )
    assert loads_envelope(output).summary["snapshot_completeness"] == "incomplete"
    assert loads_envelope(output).status is OperationStatus.PARTIAL
    assert "transient" not in output
