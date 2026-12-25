"""Benchmark workloads and independent integrity postconditions."""

from __future__ import annotations

import hashlib
import json
import shutil
from dataclasses import replace

from fixtures import File, fixture_bytes, verify

NEW = "mona"
OLD = "mona-v0.7.0"
SHELL = "curl-sha256sum"


def cmd(project, *args, status="success", exit_code=0):
    return {"args": ["--project", str(project), *map(str, args)], "status": status, "exit_code": exit_code}


def seed_location(target, source, files):
    for file in files:
        path = target / file.placement
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / file.name, path)


def remote_commands(tool, project, origin, files, *, pinned=False):
    if pinned:
        if tool == NEW:
            commands = [
                cmd(project, "add", f"{origin}/{file.name}", "--output", file.placement, "--sha256", file.sha256)
                for file in files
            ]
        else:
            project.mkdir(exist_ok=True)
            commands = [
                cmd(project, "add", f"{origin}/{file.name}", "--out", file.placement,
                    "--checksum", f"sha256:{file.sha256}")
                for file in files
            ]
        return [cmd(project, "init"), *commands]
    destinations = [f"{origin}/{file.name}" for file in files]
    if tool == NEW:
        return [cmd(project, "init"), cmd(project, "add", *destinations, "--placement", "data")]
    project.mkdir(exist_ok=True)
    return [cmd(project, "init"), cmd(project, "add", *destinations, "--out-dir", "data")]


def sync_command(tool, project, *, locked=False):
    if tool == NEW:
        return cmd(project, "sync", "--concurrency", "4", "--method", "copy")
    args = ("--locked",) if locked else ()
    return cmd(project, "sync", "--jobs", "4", *args)


def verify_command(tool, project):
    return cmd(project, "verify", "--offline") if tool == NEW else cmd(project, "check")


def measured_bytes(files):
    return sum(file.size for file in files)


def expect_network(row, files):
    assert row["body_requests"] == len(files), row
    assert row["network_payload_bytes"] == measured_bytes(files), row
    if row["tool"] == NEW:
        # Reuse refers to required fixed Content in the warm part of a task.
        # Every synthetic network workload uses unique Content per file.
        reused = row["inputs"] - row["body_requests"]
        row["reuse_fraction_without_body_get"] = reused / row["inputs"] if row["inputs"] else None


def snapshot(root):
    from mona.core.snapshot import read_snapshot

    return read_snapshot(root / "inputs.mona.json")


def checked(run, name, project, files, commands, *, tool=NEW, fetch=None, **params):
    row = run.measure(name, tool, commands, inputs=len(files), logical_payload_bytes=measured_bytes(files), **params)
    expect_network(row, files if fetch is None else fetch)
    verify(project, files)
    row["verified_files"] = len(files)
    return row


def acquisitions(run, tool, number, files):
    project = run.root / "study"
    if number == "BM-01":
        wanted = files
        fetch = files
    else:
        prior = run.root / "seed"
        first = files[:run.data_count]
        run.setup(tool, [*remote_commands(tool, prior, run.origin.url, first, pinned=True), sync_command(tool, prior)])
        verify(prior, first)
        wanted = first if number == "BM-02" else files[run.data_count // 2:]
        fetch = (
            (() if number == "BM-02" else files[run.data_count:])
            if tool == NEW else wanted
        )
    commands = [*remote_commands(tool, project, run.origin.url, wanted, pinned=True), sync_command(tool, project)]
    row = checked(run, "init_add_sync", project, wanted, commands, tool=tool, fetch=fetch)
    if tool == OLD:
        row["reuse_fraction_without_body_get"] = 0.0
    normal = verify_command(tool, project)
    run.setup(tool, [normal])
    path = project / wanted[0].placement
    original = path.read_bytes()
    path.write_bytes(bytes([original[0] ^ 1]) + original[1:])
    if tool == NEW:
        bad = cmd(project, "verify", "--offline", "--input", wanted[0].placement, status="failed")
    else:
        bad = cmd(project, "check", wanted[0].placement, exit_code=1)
        bad["result_status"] = "mismatch"
    try:
        result = run.measure("verify_same_size_mismatch", tool, [bad], inputs=1)
        if tool == NEW:
            assert "content_mismatch" in result["commands"][0]["diagnostic_codes"], result
        result["content_mismatch_detected"] = True
    finally:
        path.write_bytes(original)


def shell_acquisition(run, case, files):
    project = run.root / "study"
    prior = run.root / "seed"
    script = run.runner_dir / "fetch.sh"
    initial = files[:run.data_count]
    wanted = initial if case in {"BM-01", "BM-02"} else files[run.data_count // 2:]
    fixture_resolve = f"{run.origin.url.split('://', 1)[1]}:127.0.0.1"

    def commands(target, name, selected, seed):
        manifest = run.root / name
        manifest.write_text("".join(
            f"{run.origin.url}/{file.name}\t{file.placement}\t{file.sha256}\n" for file in selected
        ))
        return [{"args": ["bash", str(script), str(manifest), str(target), str(seed), fixture_resolve]}]

    if case != "BM-01":
        run.setup(SHELL, commands(prior, "initial.tsv", initial, ""))
        verify(prior, initial)
    fetch = wanted if case == "BM-01" else (() if case == "BM-02" else files[run.data_count:])
    row = checked(run, "apply_pinned_manifest", project, wanted,
                  commands(project, "wanted.tsv", wanted, prior if case != "BM-01" else ""),
                  tool=SHELL, fetch=fetch)
    row["reuse_fraction_without_body_get"] = (len(wanted) - len(fetch)) / len(wanted)
    # Each completion performs one successful sha256sum over exactly the verified size.
    row["hash_bytes_by_algorithm"] = {"sha256": measured_bytes(wanted)}
    row["project_specific_code_lines"] = 0
    row["reusable_script_code_lines"] = sum(
        bool(line.strip() and not line.lstrip().startswith("#")) for line in script.read_text().splitlines()
    )


def hpc(run, files):
    from mona.contracts.storage import (
        LocatedContent,
        LookupStatus,
        PoolUpdate,
        SharedPoolSpec,
        StorageTier,
    )
    from mona.core.models import Content
    from mona.storage.pools import StaticSharedPoolAdmin

    pool = run.root / "shared"
    pool.mkdir()
    cached = files[:len(files) * 3 // 4]
    paths = []
    for file in cached:
        path = pool / file.name
        shutil.copyfile(run.data / file.name, path)
        path.chmod(0o444)
        pin = Content(file.sha256, file.size)
        paths.append(LocatedContent(path, StorageTier.REGISTERED, LookupStatus.NEEDS_VERIFICATION, pin))
    specs = SharedPoolSpec("bench", pool, pool / ".mona-pool.json")
    admin = StaticSharedPoolAdmin()
    admin.apply_update(admin.plan_update(PoolUpdate(specs, tuple(paths))))
    run.setup(NEW, [cmd(run.root, "pool", "add", "bench", pool)])
    for path in pool.rglob("*"):
        path.chmod(0o555 if path.is_dir() else 0o444)

    def state():
        return {path.relative_to(pool): (path.stat().st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest())
                for path in pool.rglob("*") if path.is_file()}

    before = state()
    pool.chmod(0o555)
    project = run.root / "hpc-job"
    try:
        run.setup(NEW, remote_commands(NEW, project, run.origin.url, files, pinned=True))
        plan = run.measure("read_only_pool_plan", NEW, [cmd(project, "plan")], inputs=len(files))
        totals = plan["commands"][0]["summary"]
        assert totals["acquisition_counts"] == {"conditional_reuse": len(cached),
                                                "download": len(files) - len(cached)}, totals
        assert totals["conditional_reuse_bytes"] == measured_bytes(cached), totals
        assert plan["body_requests"] == 0, plan
        checked(run, "read_only_pool_sync", project, files, [sync_command(NEW, project)],
                fetch=files[len(cached):], shared_pool_contents=len(cached))
        assert state() == before
    finally:
        pool.chmod(0o755)
        for path in pool.rglob("*"):
            if path.is_dir():
                path.chmod(0o755)


def adoption(run, tool, files):
    project = run.root / "archive"
    seed_location(project, run.data, files)
    paths = [project / item.placement for item in files]
    before = [(path.stat().st_ino, path.stat().st_mtime_ns) for path in paths]
    if tool == NEW:
        actions = [cmd(project, "adopt", project, "--offline", "--apply")]
    else:
        actions = [cmd(project, "init"), cmd(project, "add", *[item.placement for item in files]),
                   sync_command(tool, project)]
    row = checked(run, "adopt_existing_files", project, files, actions, tool=tool, fetch=())
    assert [(path.stat().st_ino, path.stat().st_mtime_ns) for path in paths] == before
    row["existing_files_preserved"] = True
    row["reuse_fraction_without_body_get"] = None
    run.setup(tool, [verify_command(tool, project)])


def independent(run, tool, files, *, portability=False):
    prior = run.root / "first"
    run.setup(tool, [*remote_commands(tool, prior, run.origin.url, files), sync_command(tool, prior)])
    original = snapshot(prior) if tool == NEW else None
    if tool == NEW:
        share = run.root / "shared.mona.json"
        shutil.copyfile(prior / "inputs.mona.json", share)
        package_bytes = share.stat().st_size
    else:
        package_bytes = sum((prior / name).stat().st_size for name in ("mona.toml", "mona.lock"))
    first = run.root / "independent-a"
    first.mkdir()
    if tool == OLD:
        for filename in ("mona.toml", "mona.lock"):
            shutil.copyfile(prior / filename, first / filename)
    shutil.rmtree(prior)
    for name, target in enumerate((first, run.root / "different" / "directory") if portability else (first,)):
        if tool == NEW:
            action = cmd(target, "restore", share, "--target", target, "--method", "copy", "--concurrency", "4")
        else:
            action = sync_command(tool, target, locked=True)
        if portability and name:
            # Populate a differently located cache without carrying the first workspace.
            state = f"portability-state-{name}"
            source = run.root / "conditioning"
            run.setup(tool, [*remote_commands(tool, source, run.origin.url, files),
                             sync_command(tool, source)], state=state)
            shutil.rmtree(source)
        else:
            state = "fresh"
        row = checked(run, f"restore_{'warm' if name else 'cold'}", target, files, [action], tool=tool,
                      fetch=() if name else files, state=state, portable_bundle_bytes=package_bytes)
        row["restored_verified"] = True
        if original is not None:
            from mona.core.snapshot import read_snapshot

            after = read_snapshot(share)
            assert (original.dataset_id, original.snapshot_id) == (after.dataset_id, after.snapshot_id)
            row["dataset_id"] = after.dataset_id
            row["snapshot_id"] = after.snapshot_id


def fixed_project(project, origin, files, groups=0):
    from mona.core.intent import Intent, IntentSelection, Request, write_intent
    from mona.core.models import Content, LogicalInput, Selection, Source
    from mona.core.snapshot import RequestResolution, Snapshot, write_snapshot

    project.mkdir(exist_ok=True)
    requests = tuple(
        Request(f"input-{i}", "url", url=f"{origin}/{file.name}", output=file.placement)
        for i, file in enumerate(files)
    )
    items = tuple(
        LogicalInput(request.key, request.output, (Source("url", url=request.url),), Content(file.sha256, file.size))
        for request, file in zip(requests, files, strict=True)
    )
    selections = tuple(
        IntentSelection(f"group-{index}", tuple(request.key for request in requests[index::groups]))
        for index in range(groups)
    )
    intent = Intent(requests, selections)
    fixed = Snapshot(
        items,
        tuple(RequestResolution(req.key, req.fingerprint, (item.id,))
              for req, item in zip(requests, items, strict=True)),
        intent.fingerprint,
        tuple(Selection(group.name, group.members) for group in selections),
    )
    write_intent(project / "mona.toml", intent)
    write_snapshot(project / "inputs.mona.json", fixed)


def plan_scaling(run, inputs, selections, cache_entries):
    from mona.core.models import Content
    from mona.core.state import FileIdentity
    from mona.storage.cache import PrivateCache

    project = run.root / "study"
    cache = PrivateCache(run.state("default") / "cache" / "mona")
    files = []
    for index in range(max(inputs, cache_entries)):
        name = f"plan-{index}.bin"
        data = fixture_bytes(name, 256)
        pin = Content.from_bytes(data)
        if index < inputs:
            files.append(File(name, len(data), pin.sha256))
        # Index one matching Content for each two cache entries. Other cache
        # objects must be irrelevant to the plan, unlike a full hit fixture.
        if index < cache_entries:
            cached = data if index % 2 == 0 else fixture_bytes("other-" + name, 256)
            cached_pin = Content.from_bytes(cached)
            # Construct an already measured cache fixture. The timed command
            # still uses the product's cache reader and file identity checks.
            blob = cache.object_path(cached_pin)
            blob.parent.mkdir(parents=True, exist_ok=True)
            blob.write_bytes(cached)
            blob.chmod(0o444)
            record = cache._record(cached_pin.sha256)
            record.parent.mkdir(parents=True, exist_ok=True)
            record.write_text(json.dumps({
                "content": cached_pin.to_dict(),
                "identity": FileIdentity.from_stat(blob.stat()).to_json(),
            }))

    fixed_project(project, run.origin.url, files, selections)
    row = run.measure("fixed_input_plan", NEW, [cmd(project, "plan")], inputs=inputs,
                      selections=selections, cache_entries=cache_entries)
    summary = row["commands"][0]["summary"]
    assert summary["logical_inputs"] == inputs, summary
    assert summary["new_download_contents"] == inputs - (min(cache_entries, inputs) + 1) // 2, summary
    assert row["body_requests"] == row["metadata_requests"] == 0


def analysis_snapshots(run, files):
    project = run.root / "analysis"
    run.setup(NEW, [*remote_commands(NEW, project, run.origin.url, files), sync_command(NEW, project)])
    full = snapshot(project)
    captured = []
    snapshot_commands = []
    for i in range(6):
        wanted = (*files[:len(files) // 2], *files[len(files) // 2 + i:len(files) // 2 + i + 3])
        name = run.root / f"analysis-{i}.mona.json"
        scopes = [arg for item in wanted for arg in ("--path", item.placement)]
        snapshot_commands.append(cmd(project, "capture", name, "--offline", "--method", "copy", *scopes))
        captured.append((name, wanted))
    row = run.measure("retain_six_analyses", NEW, snapshot_commands, inputs=len(files), analysis_snapshots=6)
    assert row["body_requests"] == row["metadata_requests"] == 0
    for name, wanted in captured:
        from mona.core.snapshot import read_snapshot

        verified = read_snapshot(name)
        assert {item.path for item in verified.inputs} == {item.placement for item in wanted}
        verify(name.with_name(name.name.removesuffix(".mona.json") + ".data"), wanted)
    row["captured_file_placements"] = sum(len(wanted) for _, wanted in captured)
    row["reuse_fraction_without_body_get"] = 1.0
    assert full == snapshot(project)


def updates(run, files, reference_files):
    project = run.root / "study"
    prior = (*files[:-2], reference_files[0])
    addon = files[-2:]
    next_files = (*files[1:-2], *addon, reference_files[1])
    run.setup(NEW, remote_commands(NEW, project, run.origin.url, prior[:-1], pinned=True))
    path = "data/reference.bin"

    def ref_cmd(ref, key):
        return cmd(project, "add", f"{run.origin.url}/{ref.name}",
                   "--key", key, "--output", path, "--sha256", ref.sha256)

    old_ref = ref_cmd(reference_files[0], "reference")
    run.setup(NEW, [old_ref, cmd(project, "binding", "set", "reference-set", "ReferenceSet", "genome=reference"),
                    sync_command(NEW, project)])
    old = snapshot(project)
    existing_before = (project / path).read_bytes()
    target = run.root / "updated-layout"
    commands = [
        cmd(project, "binding", "delete", "reference-set"),
        cmd(project, "remove", files[0].name, "reference"),
        cmd(project, "add", *[f"{run.origin.url}/{item.name}" for item in addon], "--placement", "data"),
        # Keep the established Intent key and placement for the replacement.
        ref_cmd(reference_files[1], "reference"),
        cmd(project, "binding", "set", "reference-set", "ReferenceSet", "genome=reference"),
        cmd(project, "update", "--allow-content-change", "--method", "copy", "--concurrency", "4",
            "--target", target),
    ]
    expected = (*next_files[:-1], replace(next_files[-1], name="reference.bin"))
    row = checked(run, "add_remove_and_revise_reference", target, expected, commands,
                  fetch=(*addon, reference_files[1]), inputs_added=len(addon),
                  inputs_removed=1, references_revised=1)
    revised = snapshot(project)
    assert old.dataset_id != revised.dataset_id
    assert {item.path for item in revised.inputs} == {item.placement for item in expected}
    assert (project / path).read_bytes() == existing_before
    assert old.bindings and revised.bindings
    row["historical_placement_preserved"] = True


def partial(run, files):
    project = run.root / "origin-project"
    run.setup(NEW, remote_commands(NEW, project, run.origin.url, files))
    size = max(1, len(files) // 8)
    pilot = files[:size]
    filters = [arg for item in pilot for arg in ("--path", item.placement)]
    row = checked(
        run, "pilot_acquisition", project, pilot,
        [cmd(project, "resolve", status="unresolved"),
         cmd(project, "sync", "--concurrency", "4", "--method", "copy", *filters, status="partial")],
        adopted_inputs=len(files),
    )
    assert row["commands"][-1]["summary"]["unpinned_inputs"] == len(files) - size
    assert not (project / "inputs.mona.json").exists()
    moved = run.root / "new-environment"
    moved.mkdir()
    carried = ("mona.toml", "mona.pending.json")
    for filename in carried:
        shutil.copyfile(project / filename, moved / filename)
    assert {item.name for item in moved.iterdir()} == set(carried)
    shutil.rmtree(project)
    row = checked(run, "resume_without_original_cache_or_files", moved, files,
                  [cmd(moved, "resume", "--concurrency", "4", "--method", "copy")], state="fresh")
    assert not (moved / "mona.pending.json").exists()
    assert len(snapshot(moved).inputs) == len(files)
    row["restored_verified"] = True


def identity_requests(inputs):
    from mona.core.intent import Request
    from mona.core.snapshot import RequestResolution

    key = "benchmark-source"
    request = Request(key, "url", url="https://example.invalid/benchmark")
    return (RequestResolution(key, request.fingerprint, tuple(item.id for item in inputs)),)


def identity_fixture(input_count, binding_count):
    from mona.core.binding import Binding, Child
    from mona.core.intent import Intent
    from mona.core.models import Content, LogicalInput, Source

    items = tuple(LogicalInput(
        f"input-{i}", f"data/input-{i}.bin", (Source("url", url=f"https://example.invalid/files/{i}"),),
        Content.from_bytes(fixture_bytes(str(i), 256)),
    ) for i in range(input_count))
    bindings = tuple(
        Binding(f"pair-{i}", "Pair", (Child("R1", items[2*i].id), Child("R2", items[2*i + 1].id)))
        for i in range(binding_count)
    )
    return items, bindings, Intent().fingerprint


def identity_checks(run, files):
    from mona.core.binding import Binding, Child
    from mona.core.models import Content, Selection, Source

    local = run.root / "researcher-a"
    publicly_fetched = run.root / "researcher-b"
    files = files[:4]
    seed_location(local, run.data, files)
    actions = [
        cmd(local, "init"),
        cmd(local, "add", *[item.placement for item in files]),
        cmd(local, "binding", "set", "researcher-pair", "Pair",
            f"R1={files[0].name}", f"R2={files[1].name}"),
        cmd(local, "sync", "--offline"),
    ]
    run.setup(NEW, actions)
    actions = [
        *remote_commands(NEW, publicly_fetched, run.origin.url, files),
        cmd(publicly_fetched, "binding", "set", "archive-pair", "Pair",
            f"R1={files[0].name}", f"R2={files[1].name}"),
        sync_command(NEW, publicly_fetched),
    ]
    run.setup(NEW, actions)
    verify(local, files)
    verify(publicly_fetched, files)
    first, second = snapshot(local), snapshot(publicly_fetched)
    assert {item.id for item in first.inputs}.isdisjoint(item.id for item in second.inputs)
    assert first.dataset_id == second.dataset_id and first.snapshot_id != second.snapshot_id
    assert {item.sources[0].provider for item in first.inputs} == {"local"}
    assert {item.sources[0].provider for item in second.inputs} == {"url"}
    checks = {
        "independent_researcher_lineages": {"dataset_id": first.dataset_id,
                                            "snapshot_ids": [first.snapshot_id, second.snapshot_id]},
    }
    # Change one component at a time on one normalized document.
    def variant_inputs(fixed, inputs):
        return replace(fixed, inputs=inputs, requests=identity_requests(inputs))

    fixed = replace(second, requests=identity_requests(second.inputs))
    typed = fixed.bindings[0]
    outside = next(item for item in fixed.inputs if item.id not in {c.ref for c in typed.children})
    replacements = {
        "alternate_route": (variant_inputs(fixed, tuple(
            replace(item, sources=(Source("url", url=f"https://mirror.example.invalid/{i}"),))
            if item.id == outside.id else item for i, item in enumerate(fixed.inputs)
        )), True),
        "alternate_placement": (variant_inputs(fixed, tuple(
            replace(item, path=f"moved/{i}.bin") if item.id == outside.id else item
            for i, item in enumerate(fixed.inputs)
        )), True),
        "content_change": (variant_inputs(fixed, tuple(
            replace(item, content=Content.from_bytes(b"x" * item.content.size)) if item.id == outside.id else item
            for item in fixed.inputs
        )), False),
        "add_duplicate_content_occurrence": (variant_inputs(fixed, (
            *fixed.inputs, replace(outside, id="fifth-input", path="data/fifth.bin")
        )), False),
        "remove_input": (variant_inputs(fixed, tuple(item for item in fixed.inputs if item != outside)), False),
        "swap_binding_roles": (replace(fixed, bindings=(Binding(typed.id, "Pair", (
            Child("R1", typed.children[1].ref), Child("R2", typed.children[0].ref),
        )),)), False),
        "selection_only": (replace(fixed, selections=(Selection("cohort", (outside.id,)),)), True),
    }
    for name, (variant, same) in replacements.items():
        assert (variant.dataset_id == fixed.dataset_id) == same, name
        assert variant.snapshot_id != fixed.snapshot_id, name
        checks[name] = {"dataset_id_unchanged": same, "snapshot_id_unchanged": False,
                        "before_dataset_id": fixed.dataset_id, "after_dataset_id": variant.dataset_id,
                        "before_snapshot_id": fixed.snapshot_id, "after_snapshot_id": variant.snapshot_id}
    # Restore the saved revision after removing the researcher workspace and
    # acquiring its successor. No payloads, cache, Intent or Workspace are shared.
    historic = run.root / "historic.mona.json"
    shutil.copyfile(publicly_fetched / "inputs.mona.json", historic)
    run.setup(NEW, [cmd(publicly_fetched, "remove", files[3].name), sync_command(NEW, publicly_fetched)])
    assert snapshot(publicly_fetched).dataset_id != second.dataset_id
    shutil.rmtree(publicly_fetched)
    destination = run.root / "restored-historic"
    restoration = checked(
        run, "restore_historical_snapshot", destination, files,
        [cmd(destination, "restore", historic, "--target", destination, "--method", "copy")], state="fresh",
    )
    assert json.loads(historic.read_text())["snapshot_id"] == second.snapshot_id
    restoration["restored_verified"] = True
    checks["historic_independent_restoration"] = {"verified_files": len(files), "snapshot_id": second.snapshot_id}
    return checks
