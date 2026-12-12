from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import FrozenInstanceError, replace
from hashlib import sha256
from random import Random

import pytest

from mona.core.canonical import ValidationError
from mona.core.models import (
    AmbiguousLogicalInput,
    Content,
    LogicalInput,
    LogicalInputOrigin,
    Selection,
    Source,
    choose_logical_input_id,
    initial_logical_input_id,
    initial_logical_input_ids,
    source_url,
    validate_selections,
)


def test_content_construction_and_strict_size_and_hash():
    content = Content.from_bytes(b"identical bytes")
    assert content.sha256 == sha256(b"identical bytes").hexdigest()
    assert content.id == "sha256:" + content.sha256
    assert content.size == 15
    assert Content.from_dict(content.to_dict()) == content
    for invalid in (True, -1, 1.0, 2**53, None):
        with pytest.raises(ValidationError):
            Content(content.sha256, invalid)
    for invalid in ("A" * 64, "n" * 64, "a" * 63, None):
        with pytest.raises(ValidationError):
            Content(invalid, content.size)
    with pytest.raises(FrozenInstanceError):
        content.size = 1


def test_source_preserves_stable_archive_coordinates_and_metadata():
    metadata = {
        "geo_series": "GSE123",
        "geo_sample": "GSM456",
        "archive_sample": "SRS789",
        "experiment": "SRX432",
        "run": "SRR876",
        "read_role": "R1",
        "read_role_basis": "archive",
        "title": "解析の入力",
    }
    source = Source(
        "ena", "SRR876", "submitted", "submitter/read_A.fastq",
        "https://archive.example.org/files/read_A.fastq", metadata, {"md5": "0" * 32},
    )
    assert source.metadata == metadata
    assert Source.from_dict(source.to_dict()) == source
    metadata["run"] = "SRR111"
    assert source.metadata["run"] == "SRR876"
    with pytest.raises(TypeError):
        source.metadata["run"] = "SRR111"


@pytest.mark.parametrize("locator", [
    "ftp://files.example.org/path/file",
    "https://example.org/data/file?download=1",
    "https://example.org/%E6%97%A5%E6%9C%AC.tsv",
    "https://example.org:8443/path",
])
def test_public_url_supports_stable_locators(locator):
    assert source_url(locator) == locator
    assert Source.from_dict({"provider": "url", "url": locator}).url == locator


@pytest.mark.parametrize("locator", [
    "https://name:pass@example.org/data",
    "https://example.org/data?X-Amz-Signature=private",
    "https://example.org/data?%61ccess%5Ftoken=private",
    "https://example.org/data?X-Goog-Algorithm=private",
    "https://example.org/data?X-MS-Date=value",
    "https://example.org/data?download=1;client_secret=private",
    "https://example.org/data?SIG=private",
    "https://locate.ncbi.nlm.nih.gov/sdlr/temporary",
    "https://example.org/data#content",
    "https://example.org/%0Adata",
    "file:///home/user/data",
    "https://localhost/data",
    "https://archive.internal/data",
    "https://127.0.0.1/data",
    "http://0x7f.0.0.1/data",
    "http://[::1]/data",
    "https://192.168.0.10/data",
    "https://192.0.0.8/data",
    "https://[3fff::a]/data",
])
def test_source_rejects_authentication_or_machine_specific_locator(locator):
    with pytest.raises(ValidationError):
        Source("url", url=locator)


@pytest.mark.parametrize("record", [
    {"provider": "local", "url": "https://example.org/data"},
    {"provider": "local", "metadata": {"title": "name"}},
    {"provider": "local", "checksums": {"sha256": "a" * 64}},
    {"provider": "url"},
    {"provider": "url", "url": None},
    {"provider": "url", "url": "https://example.org/data", "member": "file"},
    {"provider": "ENA", "accession": "SRR1", "distribution": "fastq", "member": "x"},
    {"provider": "ena", "accession": "SRR1", "distribution": "fastq"},
    {"provider": "ena", "accession": "SRR1", "distribution": "fastq", "member": "../x"},
    {"provider": "ena", "accession": "SRR1", "distribution": "fastq", "member": "/tmp/x"},
    {"provider": "local", "cache_path": "/srv/dataset"},
    {"provider": "local", "metadata": {"title": None}},
    {"provider": "url", "url": "https://example.org", "metadata": {"title": "Saved in /home/user"}},
    {"provider": "url", "url": "https://example.org", "metadata": {"token": "123"}},
    {"provider": "url", "url": "https://example.org", "metadata": {"read_role_basis": "filename"}},
])
def test_source_rejects_unknown_nonportable_and_unresolved_records(record):
    with pytest.raises(ValidationError):
        Source.from_dict(record)


def test_logical_input_canonicalizes_sources_and_distinguishes_missing_content():
    local = Source("local")
    remote = Source("url", url="https://example.org/my-data")
    item = LogicalInput("item", "data/名前", (remote, local))
    assert item == replace(item, sources=(local, remote))
    assert LogicalInput.from_dict(item.to_dict()) == item
    assert "content" not in item.to_dict()
    assert "content" in replace(item, content=Content.from_bytes(b"")).to_dict()
    with pytest.raises(ValidationError, match="Duplicate source"):
        replace(item, sources=(remote, remote))
    with pytest.raises(ValidationError):
        LogicalInput.from_dict(dict(item.to_dict(), content=None))
    with pytest.raises(ValidationError):
        replace(item, sources=())
    with pytest.raises(ValidationError):
        replace(item, id="request:item")
    with pytest.raises(ValidationError):
        replace(item, path=".mona/state.json")


def test_fixed_content_and_source_sha256_must_agree():
    content = Content.from_bytes(b"expected")
    source = Source("url", url="https://example.org/file", checksums={"sha256": content.sha256})
    item = LogicalInput("record", "file", (source,), content)
    with pytest.raises(ValidationError, match="Source SHA-256"):
        replace(item, content=Content.from_bytes(b"other"))


def test_first_logical_ids_are_independent_of_provider_return_order():
    origins = [
        LogicalInputOrigin(
            "research", Source("ena", f"SRR{index}", "fastq", f"lane_{index}_{end}"),
            f"reads/lane_{index}_{end}",
        )
        for index in range(1_000) for end in (1, 2)
    ]
    expected = dict(zip((origin.path for origin in origins), initial_logical_input_ids(origins), strict=True))
    Random(2026).shuffle(origins)
    assert dict(zip((origin.path for origin in origins), initial_logical_input_ids(origins), strict=True)) == expected
    for worker_count, order in ((2, origins), (8, origins[::-1])):
        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            pending = {pool.submit(initial_logical_input_id, origin): origin.path for origin in order}
            assert {pending[task]: task.result() for task in as_completed(pending)} == expected
    assert len(set(expected.values())) == 2_000


def test_logical_registration_distinguishes_duplicates_and_intentional_occurrences():
    source = Source("ena", "SRR1", "fastq", "r1.fastq")
    origin = LogicalInputOrigin("study", source, "reads/r1.fastq")
    moved = replace(origin, path="archive/r1.fastq")
    assert initial_logical_input_id(moved) == initial_logical_input_id(origin)
    with pytest.raises(ValidationError, match="Duplicate logical occurrence"):
        initial_logical_input_ids((origin, moved))
    repeated = replace(moved, occurrence_key="replicate")
    second_request = replace(origin, request_key="second-analysis")
    assert len(set(initial_logical_input_ids((origin, repeated, second_request)))) == 3
    relocated_source = replace(source, metadata={"title": "rename"}, url="https://other.example.org/a")
    assert initial_logical_input_id(replace(origin, source=relocated_source)) == initial_logical_input_id(origin)
    local = LogicalInputOrigin("study", Source("local"), "reads/r1.fastq", occurrence_key="sample-A")
    assert initial_logical_input_id(local) == initial_logical_input_id(replace(local, path="archive/r1.fastq"))
    local_without_key = replace(local, occurrence_key=None)
    assert initial_logical_input_id(local_without_key) != initial_logical_input_id(
        replace(local_without_key, path="archive/r1.fastq")
    )
    assert LogicalInputOrigin.from_dict(local.to_dict()) == local


def test_logical_id_inheritance_requires_evidence_or_explicit_correspondence():
    origin = LogicalInputOrigin("study", Source("local"), "reads/old.fq")
    saved_id = initial_logical_input_id(origin)
    new_origin = LogicalInputOrigin("study", Source("url", url="https://example.org/new"), "reads/renamed.fq")
    item = LogicalInput(saved_id, origin.path, (origin.source,), Content.from_bytes(b"original"))
    changed = replace(
        item, id=choose_logical_input_id(new_origin, [saved_id], matches=[saved_id]),
        sources=(new_origin.source,), path=new_origin.path, content=Content.from_bytes(b"revision"),
    )
    assert changed.id == item.id
    assert initial_logical_input_id(new_origin) != item.id
    assert choose_logical_input_id(new_origin, [saved_id]) == initial_logical_input_id(new_origin)
    with pytest.raises(AmbiguousLogicalInput) as error:
        choose_logical_input_id(new_origin, [saved_id, "another"], matches=["another", saved_id])
    assert error.value.matches == tuple(sorted(["another", saved_id]))
    assert choose_logical_input_id(
        new_origin, [saved_id, "another"], matches=["another", saved_id], explicit_id=saved_id,
    ) == saved_id
    with pytest.raises(ValidationError):
        choose_logical_input_id(new_origin, [saved_id], explicit_id="another")


def test_selection_models_many_to_many_without_sharing_parentage():
    a = LogicalInput("a", "files/a", (Source("local"),))
    b = LogicalInput("b", "files/b", (Source("local"),))
    pilot = Selection("試走", ("b", "a"))
    validate_selections((pilot, Selection("full", ("a",))), (a, b))
    validate_selections((replace(pilot, members=("b",)), Selection("full", ("a",))), (a, b))
    assert Selection.from_dict(pilot.to_dict()).members == ("a", "b")
    with pytest.raises(ValidationError):
        Selection("duplicate", ("a", "a"))
    with pytest.raises(ValidationError):
        validate_selections((pilot, replace(pilot, members=("a",))), (a, b))
    with pytest.raises(ValidationError):
        validate_selections((Selection("unknown", ("c",)),), (a, b))
