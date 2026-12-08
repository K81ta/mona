import pytest

from mona.models import SpecError
from mona.planner import expand, expand_source, parse_source


def test_local_declarations_preserve_paths_without_reading_files():
    paths = {"paths": ["fastq/R2.fq.gz", "fastq/R1.fq.gz"]}
    assert expand("local", paths, client=None, diagnostic=pytest.fail) == [
        {"out": "fastq/R1.fq.gz", "source": {"kind": "local"}},
        {"out": "fastq/R2.fq.gz", "source": {"kind": "local"}},
    ]


@pytest.mark.parametrize(("paths", "options", "message"), [
    ([], {}, "one or more file paths"),
    (["a", "a"], {}, "duplicate destination"),
    (["a", "a/b"], {}, "destination path collision"),
    (["a", "../b"], {}, "unsafe"),
    (["a"], {"out_dir": "data"}, "supplied paths"),
])
def test_local_validates_the_entire_batch(paths, options, message):
    with pytest.raises(SpecError, match=message):
        expand("local", {"paths": paths}, client=None, diagnostic=pytest.fail, **options)


class ReadsCatalogue:
    def __init__(self, accession, distribution, members):
        self.accession = accession
        self.distribution = distribution
        self.members = members

    def search_reads(self, accession, distribution, *, diagnostic):
        assert (accession, distribution) == (self.accession, self.distribution)
        return [
            {"archive": archive, "run": run, "distribution": distribution, "file": member, "status": "ok"}
            for archive, run, member in self.members
        ], [], False


@pytest.fixture
def study():
    return ReadsCatalogue("GSE12", "submitted", [
        ("ncbi", "SRR2", "single.bam"),
        ("ena", "SRR1", "R2.fq.gz"),
        ("ena", "SRR1", "R1.fq.gz"),
        ("ena", "SRR1", "by-lane/unpaired.fq.gz"),
    ])


def test_reads_expand_per_file_and_retain_literal_member_paths(study):
    source = parse_source("reads:GSE12@submitted")
    assert expand_source(source, client=study, diagnostic=pytest.fail) == [
        {"out": "data/GSE12/SRR1/R1.fq.gz",
         "source": {"kind": "reads", "run": "SRR1", "archive": "ena",
                    "distribution": "submitted", "member": "R1.fq.gz"}},
        {"out": "data/GSE12/SRR1/R2.fq.gz",
         "source": {"kind": "reads", "run": "SRR1", "archive": "ena",
                    "distribution": "submitted", "member": "R2.fq.gz"}},
        {"out": "data/GSE12/SRR1/by-lane/unpaired.fq.gz",
         "source": {"kind": "reads", "run": "SRR1", "archive": "ena",
                    "distribution": "submitted", "member": "by-lane/unpaired.fq.gz"}},
        {"out": "data/GSE12/SRR2/single.bam",
         "source": {"kind": "reads", "run": "SRR2", "archive": "ncbi",
                    "distribution": "submitted", "member": "single.bam"}},
    ]


@pytest.mark.parametrize(("options", "path"), [
    ({}, "data/SRR1/R1.fq.gz"),
    ({"out_dir": "fastq"}, "fastq/SRR1/R1.fq.gz"),
    ({"out_dir": "."}, "SRR1/R1.fq.gz"),
    ({"out": "fastq/custom.gz"}, "fastq/custom.gz"),
])
def test_single_read_placements(options, path):
    client = ReadsCatalogue("SRR1", "ena_fastq", [("ena", "SRR1", "R1.fq.gz")])
    entry, = expand_source(parse_source("reads:SRR1"), client=client, diagnostic=pytest.fail, **options)
    assert entry["out"] == path
    assert entry["source"] == {"kind": "reads", "archive": "ena", "run": "SRR1",
                               "distribution": "ena_fastq", "member": "R1.fq.gz"}


@pytest.mark.parametrize("options", [
    {"out": "x", "out_dir": "x"}, {"out": "../x"}, {"out_dir": "x/"}, {"out_dir": "/x"},
    {"out_dir": "mona.lock"},
])
def test_invalid_placement_does_not_reach_archive(options):
    with pytest.raises(SpecError):
        expand_source(parse_source("reads:SRR1"), client=None, diagnostic=pytest.fail, **options)


def test_only_exactly_one_remote_member_can_use_out(study):
    with pytest.raises(SpecError, match="--out requires one file"):
        expand_source(parse_source("reads:GSE12@submitted"), client=study, out="custom.gz", diagnostic=pytest.fail)


def test_reference_selection_omits_unsafe_catalogue_paths():
    class Catalogue:
        def reference_inventory(self, spec, *, diagnostic):
            identity = {"kind": "reference", **spec}
            return [({"file": member}, {**identity, "member": member}) for member in ("ok.gz", "../escape.gz")]

    messages = []
    source = parse_source("ensembl:116/mus_musculus/GRCm39")
    entry, = expand_source(source, client=Catalogue(), diagnostic=messages.append)
    assert entry["out"] == "data/ensembl/ok.gz"
    assert messages == ["ignoring unregistrable catalogue file '../escape.gz'"]


def test_reference_selection_uses_structured_identity_and_literal_member():
    class Catalogue:
        def reference_inventory(self, spec, *, diagnostic):
            assert spec == {"provider": "gencode", "release": "M38"}
            member = "nested/gencode.vM38.annotation.gtf.gz"
            return [({"file": member}, {"kind": "reference", **spec, "release": "m38", "member": member})]

    entry, = expand_source(parse_source("gencode:m38"), client=Catalogue(), globs=["*.gtf.gz"],
                           out_dir="refs", diagnostic=pytest.fail)
    assert entry == {
        "out": "refs/nested/gencode.vM38.annotation.gtf.gz",
        "source": {"kind": "reference", "provider": "gencode", "release": "M38",
                   "member": "nested/gencode.vM38.annotation.gtf.gz"},
    }
