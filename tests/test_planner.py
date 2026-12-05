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
    (["a"], {"name": "label"}, "supplied paths"),
])
def test_local_validates_the_entire_batch(paths, options, message):
    with pytest.raises(SpecError, match=message):
        expand("local", {"paths": paths}, resolve=unexpected, **options)


def study(category, name, spec):
    assert category == "reads"
    assert spec == {"accession": "GSE12", "format": "submitted"}
    return {"files": [
        {"run": "SRR2", "archive": "ncbi", "member": "single.fq.gz",
         "url": "https://host/sdlr/private", "transfer_url": "https://host/sdlr/private"},
        {"run": "SRR1", "archive": "ena", "member": "R2.fq.gz", "url": "https://host/R2.fq.gz",
         "size_bytes": 29, "checksum": "md5:" + "f" * 32},
        {"run": "SRR1", "archive": "ena", "member": "R1.fq.gz", "url": "https://host/R1.fq.gz?token=old"},
        {"run": "SRR1", "archive": "ena", "member": "unpaired.fq.gz"},
    ]}


def test_reads_expand_per_file_and_never_carry_temporary_or_published_metadata():
    assert expand("reads", {"accession": "GSE12", "format": "submitted"}, resolve=study) == [
        {"out": "data/GSE12/SRR1/R1.fq.gz",
         "source": {"kind": "reads", "run": "SRR1", "archive": "ena",
                    "format": "submitted", "member": "R1.fq.gz"}},
        {"out": "data/GSE12/SRR1/R2.fq.gz",
         "source": {"kind": "reads", "run": "SRR1", "archive": "ena",
                    "format": "submitted", "member": "R2.fq.gz", "url": "https://host/R2.fq.gz"}},
        {"out": "data/GSE12/SRR1/unpaired.fq.gz",
         "source": {"kind": "reads", "run": "SRR1", "archive": "ena",
                    "format": "submitted", "member": "unpaired.fq.gz"}},
        {"out": "data/GSE12/SRR2/single.fq.gz",
         "source": {"kind": "reads", "run": "SRR2", "archive": "ncbi",
                    "format": "submitted", "member": "single.fq.gz"}},
    ]


def one_read(*args):
    return {"files": [{"run": "SRR1", "archive": "ena", "member": "R1.fq.gz"}]}


@pytest.mark.parametrize(("options", "path"), [
    ({}, "data/SRR1/R1.fq.gz"),
    ({"name": "experiment"}, "data/experiment/SRR1/R1.fq.gz"),
    ({"out_dir": "fastq"}, "fastq/SRR1/R1.fq.gz"),
    ({"out_dir": "."}, "SRR1/R1.fq.gz"),
    ({"out": "fastq/custom.gz"}, "fastq/custom.gz"),
])
def test_single_read_placements(options, path):
    entry, = expand("reads", {"accession": "SRR1"}, resolve=one_read, **options)
    assert entry["out"] == path
    assert entry["source"] == {"kind": "reads", "archive": "ena", "run": "SRR1",
                               "format": "ena_fastq", "member": "R1.fq.gz"}


@pytest.mark.parametrize("options", [
    {"out": "x", "out_dir": "x"}, {"out": "../x"}, {"out_dir": "x/"}, {"out_dir": "/x"},
    {"out_dir": "mona.lock"}, {"name": "x/y"}, {"name": "."},
])
def test_invalid_placement_does_not_reach_archive(options):
    with pytest.raises(SpecError):
        expand("reads", {"accession": "SRR1"}, resolve=unexpected, **options)


def test_only_exactly_one_remote_member_can_use_out():
    with pytest.raises(SpecError, match="--out requires one file"):
        expand("reads", {"accession": "GSE12", "format": "submitted"}, resolve=study, out="custom.gz")


def test_reference_selection_validates_all_generated_paths():
    def bad_distribution(*args):
        return {
            "resolved": {"provider": "ensembl", "distribution": "numbered:116:mouse:GRCm39", "release": "116"},
            "files": [{"member": "ok.gz"}, {"member": "../escape.gz"}],
        }

    with pytest.raises(SpecError, match="unsafe"):
        expand("reference", {}, resolve=bad_distribution)
