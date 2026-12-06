import pytest

from mona.models import SpecError
from mona.planner import expand


def unexpected(*args):
    pytest.fail(f"unexpected catalog request: {args}")


def test_local_declarations_preserve_paths_without_reading_files():
    assert expand("local", {"paths": ["fastq/R2.fq.gz", "fastq/R1.fq.gz"]}, resolve=unexpected) == [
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
        expand("local", {"paths": paths}, resolve=unexpected, **options)


def study(category, label, spec):
    assert category == "reads"
    assert label == "GSE12"
    assert spec == {"accession": "GSE12", "distribution": "submitted"}
    return {"files": [
        {"kind": "reads", "archive": "ncbi", "run": "SRR2", "distribution": "submitted", "member": "single.bam"},
        {"kind": "reads", "archive": "ena", "run": "SRR1", "distribution": "submitted", "member": "R2.fq.gz"},
        {"kind": "reads", "archive": "ena", "run": "SRR1", "distribution": "submitted", "member": "R1.fq.gz"},
        {"kind": "reads", "archive": "ena", "run": "SRR1", "distribution": "submitted", "member": "by-lane/unpaired.fq.gz"},
    ]}


def test_reads_expand_per_file_and_retain_literal_member_paths():
    assert expand("reads", {"accession": "GSE12", "distribution": "submitted"}, resolve=study) == [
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


def one_read(*args):
    return {"files": [{"kind": "reads", "run": "SRR1", "archive": "ena", "distribution": "ena_fastq",
                       "member": "R1.fq.gz"}]}


@pytest.mark.parametrize(("options", "path"), [
    ({}, "data/SRR1/R1.fq.gz"),
    ({"out_dir": "fastq"}, "fastq/SRR1/R1.fq.gz"),
    ({"out_dir": "."}, "SRR1/R1.fq.gz"),
    ({"out": "fastq/custom.gz"}, "fastq/custom.gz"),
])
def test_single_read_placements(options, path):
    entry, = expand("reads", {"accession": "SRR1"}, resolve=one_read, **options)
    assert entry["out"] == path
    assert entry["source"] == {"kind": "reads", "archive": "ena", "run": "SRR1",
                               "distribution": "ena_fastq", "member": "R1.fq.gz"}


@pytest.mark.parametrize("options", [
    {"out": "x", "out_dir": "x"}, {"out": "../x"}, {"out_dir": "x/"}, {"out_dir": "/x"},
    {"out_dir": "mona.lock"},
])
def test_invalid_placement_does_not_reach_archive(options):
    with pytest.raises(SpecError):
        expand("reads", {"accession": "SRR1"}, resolve=unexpected, **options)


def test_only_exactly_one_remote_member_can_use_out():
    with pytest.raises(SpecError, match="--out requires one file"):
        expand("reads", {"accession": "GSE12", "distribution": "submitted"}, resolve=study, out="custom.gz")


def test_reference_selection_validates_all_generated_paths():
    def bad_distribution(*args):
        identity = {"kind": "reference", "provider": "ensembl", "release": "116", "species": "mus_musculus",
                    "assembly": "GRCm39"}
        return {"files": [{**identity, "member": "ok.gz"}, {**identity, "member": "../escape.gz"}]}

    with pytest.raises(SpecError, match="unsafe"):
        expand("reference", {}, resolve=bad_distribution)


def test_reference_selection_uses_structured_identity_and_literal_member():
    spec = {"provider": "gencode", "release": "M38", "files": ["*.gtf.gz"]}

    def resolve(category, label, filters):
        assert (category, label, filters) == ("reference", "gencode", spec)
        return {"files": [{"kind": "reference", "provider": "gencode", "release": "m38",
                           "member": "nested/gencode.vM38.annotation.gtf.gz"}]}

    entry, = expand("reference", spec, resolve=resolve, out_dir="refs")
    assert entry == {
        "out": "refs/nested/gencode.vM38.annotation.gtf.gz",
        "source": {"kind": "reference", "provider": "gencode", "release": "M38",
                   "member": "nested/gencode.vM38.annotation.gtf.gz"},
    }
