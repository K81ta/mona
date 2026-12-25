from __future__ import annotations

import shutil
from dataclasses import replace
from hashlib import md5
from pathlib import Path

import pytest

from mona.contracts.common import ExecutionPolicy
from mona.contracts.diagnostics import ErrorCode, OperationError
from mona.contracts.sources import (
    AdoptionDisposition,
    AdoptionEngine,
    AdoptionFormat,
    AdoptionInput,
    AdoptionRelation,
    ChecksumEvidence,
    Distribution,
    DistributionEvidence,
    EvidenceBasis,
    UpstreamObservation,
    UpstreamStatus,
)
from mona.contracts.storage import Visibility
from mona.core.models import Content, Source
from mona.core.snapshot import dumps_snapshot, loads_snapshot
from mona.sources.adoption import GenericAdoptionEngine

FIXTURES = Path(__file__).parents[1] / "fixtures/sources/adoption"
OFFLINE = ExecutionPolicy(offline=True, allow_download=False, allow_copy=False, write_cache=False)


def _distribution(
    source: Source, raw: bytes, *, basis=EvidenceBasis.CURRENT_UPSTREAM, method="sha256", have_size=True,
) -> Distribution:
    content = Content.from_bytes(raw)
    checksum = content.sha256 if method == "sha256" else md5(raw, usedforsecurity=False).hexdigest()
    return Distribution(
        source,
        DistributionEvidence(content.size if have_size else None, (ChecksumEvidence(method, checksum, basis),)),
    )


class _Recorder:
    def __init__(self):
        self.registrations = []

    def register(self, request):
        self.registrations.append(request)
        return ()


class _Registry:
    def __init__(self, distributions=()):
        self.dist = {item.source.member or item.source.url: item for item in distributions}
        self.calls = []

    def get(self, provider):
        self.calls.append(provider)
        return self

    def inspect(self, sources, *, policy):
        assert policy.network_allowed and not policy.body_download_allowed
        assert policy.max_download_bytes == 0
        self.calls.append(sources)
        return tuple(
            UpstreamObservation(source, UpstreamStatus.AVAILABLE, current)
            if (current := self.dist.get(source.member or source.url))
            else UpstreamObservation(source, UpstreamStatus.UNKNOWN)
            for source in sources
        )


@pytest.mark.parametrize(("filename", "format"), [
    ("inventory.csv", AdoptionFormat.DELIMITED),
    ("inventory.sha256", AdoptionFormat.CHECKSUM_LIST),
    ("inventory.paths", AdoptionFormat.FILES),
])
def test_generic_inventory_and_private_registration(tmp_path, filename, format):
    root = tmp_path / "project"
    shutil.copytree(FIXTURES, root)
    storage = _Recorder()
    registry = _Registry()
    engine = GenericAdoptionEngine(registry, storage=storage)
    assert isinstance(engine, AdoptionEngine)
    request = AdoptionInput(root, metadata_files=(Path(filename),))
    assert engine.probe(request) == (format,)
    first = engine.plan(request, policy=OFFLINE)
    second = engine.plan(request, policy=OFFLINE)
    assert engine.inventory(first) == engine.inventory(second)
    assert not storage.registrations
    data = root / "payload.txt"
    observed = data.stat()
    snapshot = engine.adopt(first, policy=OFFLINE)
    assert loads_snapshot(dumps_snapshot(snapshot)) == snapshot
    assert snapshot.intent_fingerprint == engine.intent(first).fingerprint
    assert snapshot.inputs[0].sources == (Source("local"),)
    assert snapshot.inputs[0].path == "payload.txt"
    assert snapshot.inputs[0].content == Content.from_bytes(data.read_bytes())
    assert not snapshot.bindings
    assert data.stat() == observed
    assert registry.calls == []
    registration, = storage.registrations
    assert registration.root == root
    assert registration.visibility is Visibility.PROJECT_PRIVATE
    assert registration.inventory == engine.inventory(first)


def test_intent_files_and_deterministic_inventory(tmp_path):
    (tmp_path / "inputs").mkdir()
    (tmp_path / "inputs/data").write_bytes(b"raw")
    (tmp_path / "notes").write_bytes(b"notes")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git/hidden").write_bytes(b"hidden")
    engine = GenericAdoptionEngine()
    scope = AdoptionInput(tmp_path, (Path("notes"), Path("inputs")))
    inventory = engine.inventory(engine.plan(scope, policy=OFFLINE))
    all_files = engine.plan(AdoptionInput(tmp_path), policy=OFFLINE)
    assert [entry.path for entry in inventory.entries] == ["inputs/data", "notes"]
    assert engine.inventory(all_files) == inventory
    file_plan = engine.plan(AdoptionInput(tmp_path / "inputs/data"), policy=OFFLINE)
    assert file_plan.request.root == tmp_path / "inputs"
    assert engine.adopt(file_plan, policy=OFFLINE).inputs[0].path == "data"


def test_generic_source_matching_measures_and_preserves_concrete_member(tmp_path):
    payload = b"current archive bytes"
    file = tmp_path / "renamed"
    file.write_bytes(payload)
    (tmp_path / "files.tsv").write_text(
        "filename\tarchive\tidentifier\tformat\tname\nrenamed\tena\tSRR5\tena_fastq\tarchive.fastq.gz\n"
    )
    source = Source("ena", "SRR5", "ena_fastq", "archive.fastq.gz")
    registry = _Registry((_distribution(source, payload, method="md5"),))
    engine = GenericAdoptionEngine(registry)
    request = AdoptionInput(
        tmp_path, metadata_files=(Path("files.tsv"),),
        column_mapping=tuple(zip(
            ("path", "provider", "accession", "distribution", "member"),
            ("filename", "archive", "identifier", "format", "name"),
            strict=True,
        )),
    )
    plan = engine.plan(request, policy=ExecutionPolicy())
    match, = plan.matches
    assert match.disposition is AdoptionDisposition.PUBLIC
    assert match.entry.relation is AdoptionRelation.RENAMED
    assert match.source is not None and match.source.member == "archive.fastq.gz"
    assert match.entry.declared_checksums[0].basis is EvidenceBasis.CURRENT_UPSTREAM
    assert registry.calls == ["ena", (source,)]
    snapshot = engine.adopt(plan, policy=ExecutionPolicy())
    assert snapshot.inputs[0].path == "renamed"
    assert snapshot.inputs[0].content == Content.from_bytes(payload)
    assert engine.intent(plan).requests[0].members == ("archive.fastq.gz",)


def test_ambiguous_current_matches_require_an_explicit_choice(tmp_path):
    (tmp_path / "reads").write_bytes(b"same bytes")
    a = Source("ena", "SRR1", "ena_fastq", "source1")
    b = Source("ena", "SRR2", "ena_fastq", "source2")
    engine = GenericAdoptionEngine(distributions=(_distribution(a, b"same bytes"), _distribution(b, b"same bytes")))
    plan = engine.plan(AdoptionInput(tmp_path), policy=OFFLINE)
    match, = plan.matches
    assert match.disposition is AdoptionDisposition.UNRESOLVED
    assert match.content == Content.from_bytes(b"same bytes")
    assert match.source is None
    assert match.diagnostics[0].code is ErrorCode.SOURCE_AMBIGUOUS
    with pytest.raises(OperationError, match="unresolved"):
        engine.adopt(plan, policy=OFFLINE)
    choose_a = engine.choose_public(plan, path="reads", source=a, policy=OFFLINE)
    assert engine.adopt(choose_a, policy=OFFLINE).inputs[0].sources[0].accession == "SRR1"
    as_local = engine.choose_local(plan, paths=("reads",))
    assert engine.adopt(as_local, policy=OFFLINE).inputs[0].sources == (Source("local"),)


@pytest.mark.parametrize(("basis", "size"), [(EvidenceBasis.HISTORICAL_RECORD, True), (EvidenceBasis.CURRENT_UPSTREAM, False)])
def test_missing_authoritative_checksum_or_size_cannot_prove_md5_identity(tmp_path, basis, size):
    (tmp_path / "reads").write_bytes(b"same bytes")
    (tmp_path / "files.csv").write_text("path,provider,accession,distribution,member\nreads,ena,SRR1,ena_fastq,reads\n")
    source = Source("ena", "SRR1", "ena_fastq", "reads")
    dist = _distribution(source, b"same bytes", method="md5", basis=basis, have_size=size)
    scope = AdoptionInput(tmp_path, metadata_files=(Path("files.csv"),))
    engine = GenericAdoptionEngine(distributions=(dist,))
    match, = engine.plan(scope, policy=OFFLINE).matches
    assert match.disposition is AdoptionDisposition.LOCAL
    assert match.entry.relation is AdoptionRelation.INSUFFICIENT_METADATA


def test_unknown_and_url_declarations_do_not_disclose_private_paths_by_default(tmp_path):
    (tmp_path / "private.sample").write_bytes(b"private")
    (tmp_path / "files.csv").write_text("path,url\nprivate.sample,https://archive.example.org/private.sample\n")
    registry = _Registry()
    engine = GenericAdoptionEngine(registry)
    assert engine.plan(AdoptionInput(tmp_path), policy=ExecutionPolicy()).matches
    request = AdoptionInput(tmp_path, metadata_files=(Path("files.csv"),))
    match, = engine.plan(request, policy=ExecutionPolicy()).matches
    assert match.disposition is AdoptionDisposition.LOCAL
    assert registry.calls == []
    source = Source("url", url="https://archive.example.org/private.sample")
    registry.dist[source.url] = _distribution(source, b"private")
    opt_in = GenericAdoptionEngine(registry, allow_url_metadata=True)
    assert opt_in.plan(request, policy=ExecutionPolicy()).matches[0].disposition is AdoptionDisposition.PUBLIC
    assert registry.calls == ["url", (source,)]


def test_symlink_and_absolute_scope_blocks_data_and_metadata(tmp_path):
    outside = tmp_path / "external"
    outside.mkdir()
    (outside / "secret").write_bytes(b"external")
    (outside / "private.csv").write_text("path\nsecret\n")
    root = tmp_path / "project"
    root.mkdir()
    (root / "linked_dir").symlink_to(outside, target_is_directory=True)
    (root / "linked_data").symlink_to(outside / "secret")
    (root / "linked.csv").symlink_to(outside / "private.csv")
    (root / "own").write_bytes(b"inside")
    engine = GenericAdoptionEngine()
    assert [m.entry.path for m in engine.plan(AdoptionInput(root), policy=OFFLINE).matches] == ["own"]
    bad = (
        AdoptionInput(root, files=(outside / "secret",)),
        AdoptionInput(root, files=(Path("linked_dir/secret"),)),
        AdoptionInput(root, files=(Path("linked_data"),)),
        AdoptionInput(root, metadata_files=(Path("linked.csv"),)),
        AdoptionInput(root, metadata_files=(outside / "private.csv",)),
        AdoptionInput(root / "linked_dir"),
    )
    for request in bad:
        with pytest.raises(OperationError) as error:
            engine.plan(request, policy=OFFLINE)
        assert error.value.diagnostic.code is ErrorCode.INVALID_PATH
        assert str(outside) not in str(error.value)


def test_revalidation_detects_changed_and_missing_files(tmp_path):
    path = tmp_path / "data"
    path.write_bytes(b"AAAA")
    engine = GenericAdoptionEngine()
    request = AdoptionInput(tmp_path, (Path("data"),))
    plan = engine.plan(request, policy=OFFLINE)
    path.write_bytes(b"CCCC")
    with pytest.raises(OperationError) as changed:
        engine.adopt(plan, policy=OFFLINE)
    assert changed.value.diagnostic.code is ErrorCode.PROJECT_CHANGED
    path.unlink()
    with pytest.raises(OperationError) as missing:
        engine.adopt(plan, policy=OFFLINE)
    assert missing.value.diagnostic.code is ErrorCode.CONTENT_MISSING


def test_user_checksum_mismatch_requires_explicit_acceptance(tmp_path):
    (tmp_path / "data").write_bytes(b"current")
    (tmp_path / "list.csv").write_text(f"path,sha256\ndata,{'f' * 64}\n")
    engine = GenericAdoptionEngine()
    scope = AdoptionInput(tmp_path, metadata_files=(Path("list.csv"),), format=AdoptionFormat.DELIMITED)
    plan = engine.plan(scope, policy=OFFLINE)
    assert plan.matches[0].diagnostics[0].code is ErrorCode.CONTENT_MISMATCH
    local = engine.choose_local(plan, paths=("data",))
    assert engine.adopt(local, policy=OFFLINE).inputs[0].content == Content.from_bytes(b"current")


def test_current_member_or_check_mismatch_cannot_establish_same_content(tmp_path):
    raw = b"current archive bytes"
    (tmp_path / "local").write_bytes(raw)
    (tmp_path / "files.csv").write_text("path,provider,accession,distribution,member\nlocal,ena,SRR1,ena_fastq,member\n")
    source = Source("ena", "SRR1", "ena_fastq", "member")
    different = _distribution(source, b"changed bytes")
    mismatched_key = replace(_distribution(source, raw), source=replace(source, distribution="submitted"))
    request = AdoptionInput(tmp_path, metadata_files=(Path("files.csv"),))
    for dist in different, mismatched_key:
        registry = _Registry((dist,))
        plan = GenericAdoptionEngine(registry).plan(request, policy=ExecutionPolicy())
        assert plan.matches[0].disposition is AdoptionDisposition.LOCAL
        assert plan.matches[0].source == Source("local")


def test_conflicting_explicit_checksums_remain_unresolved(tmp_path):
    (tmp_path / "data").write_bytes(b"one copy")
    current = Content.from_bytes(b"one copy").sha256
    other = Content.from_bytes(b"other copy").sha256
    (tmp_path / "inventory.csv").write_text(f"path,sha256\ndata,{current}\ndata,{other}\n")
    request = AdoptionInput(tmp_path, metadata_files=(Path("inventory.csv"),))
    match, = GenericAdoptionEngine().plan(request, policy=OFFLINE).matches
    assert match.disposition is AdoptionDisposition.UNRESOLVED
    assert match.diagnostics[0].code is ErrorCode.CONTENT_MISMATCH


def test_adoption_reuses_common_provider_aliases(tmp_path):
    (tmp_path / "data").write_bytes(b"archive bytes")
    (tmp_path / "inventory.csv").write_text(
        "path,provider,accession,distribution,member\ndata,ncbi_sra,SRR000001,sra_normalized,SRR000001\n"
    )
    live = _distribution(Source("ncbi", "SRR000001", "sra_normalized", "SRR000001"), b"archive bytes")
    registry = _Registry((live,))
    request = AdoptionInput(tmp_path, metadata_files=(Path("inventory.csv"),))
    match, = GenericAdoptionEngine(registry).plan(request, policy=ExecutionPolicy()).matches
    assert match.disposition is AdoptionDisposition.PUBLIC
    assert match.source.provider == "ncbi"
    assert registry.calls == ["ncbi", (live.source,)]
