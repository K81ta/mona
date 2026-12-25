from pathlib import Path

import pytest

from mona.contracts.common import ExecutionPolicy
from mona.contracts.sources import (
    AdoptionDisposition,
    AdoptionFormat,
    AdoptionInput,
    ChecksumEvidence,
    Distribution,
    DistributionEvidence,
    EvidenceBasis,
    UpstreamObservation,
    UpstreamStatus,
)
from mona.core.models import Content, Source
from mona.sources.adoption import GenericAdoptionEngine


@pytest.mark.parametrize("second_source", [
    None,
    Source("ena", "SRR2", "ena_fastq", "SRR2_1.fastq.gz"),
    Source("ena", "SRR1", "ena_fastq", "SRR1_2.fastq.gz"),
], ids=["no-public-coordinate", "other-run", "other-member-of-same-run"])
def test_registry_evidence_is_scoped_to_each_adoption_row(tmp_path, second_source):
    payload = b"identical representation"
    (tmp_path / "first.fastq.gz").write_bytes(payload)
    (tmp_path / "second.fastq.gz").write_bytes(payload)
    first = Source("ena", "SRR1", "ena_fastq", "SRR1_1.fastq.gz")
    expected = {first, second_source} - {None}
    rows = [("first.fastq.gz", first), ("second.fastq.gz", second_source)]
    csv_rows = ["path,provider,accession,distribution,member"]
    for path, source in rows:
        coordinates = (source.provider, source.accession, source.distribution, source.member) if source else ("",) * 4
        csv_rows.append(",".join((path, *coordinates)))
    (tmp_path / "inventory.csv").write_text("\n".join(csv_rows) + "\n", encoding="utf-8")
    content = Content.from_bytes(payload)
    evidence = DistributionEvidence(content.size, (ChecksumEvidence("sha256", content.sha256, EvidenceBasis.CURRENT_UPSTREAM),))
    lookups = []

    class Registry:
        def get(self, provider):
            assert provider == "ena"
            return self

        def inspect(self, sources, *, policy):
            assert not policy.body_download_allowed
            lookups.extend(sources)
            assert set(sources) == expected
            return tuple(UpstreamObservation(source, UpstreamStatus.AVAILABLE, Distribution(source, evidence)) for source in sources)

    engine = GenericAdoptionEngine(Registry())
    inputs = AdoptionInput(tmp_path, metadata_files=(Path("inventory.csv"),), format=AdoptionFormat.DELIMITED)
    plan = engine.plan(inputs, policy=ExecutionPolicy())
    a, b = plan.matches
    assert (a.entry.path, a.disposition, a.source.member) == ("first.fastq.gz", AdoptionDisposition.PUBLIC, first.member)
    assert a.content == b.content == content
    assert b.entry.path == "second.fastq.gz"
    if second_source is None:
        assert b.disposition is AdoptionDisposition.LOCAL and b.source == Source("local")
        assert not b.entry.possible_sources
    else:
        assert b.disposition is AdoptionDisposition.PUBLIC
        assert (b.source.accession, b.source.member) == (second_source.accession, second_source.member)
    assert set(lookups) == expected
