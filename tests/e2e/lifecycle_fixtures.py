"""Synthetic archive catalogues and helpers shared by the lifecycle tests."""

from gzip import compress
from hashlib import md5

import httpx

from mona.core.models import Content
from mona.core.snapshot import read_snapshot
from mona.storage.cache import PrivateCache
from mona.storage.external import ExternalRegistry
from mona.storage.service import StorageService
from mona.storage.transfer import TransferEngine

STUDY = "PRJEB990000"
GENOME = "GRCh38.primary_assembly.genome.fa.gz"
READ_KEYS = ("mona.toml", "mona.pending.json")


def run_number(index):
    return f"ERR{99000000 + index}"


def accession_source(run, member=None):
    return {
        "provider": "ena",
        "accession": run,
        "distribution": "ena_fastq",
        "member": member or f"{run}.fastq.gz",
    }


def fastq(archive, run, *, mate=None, bases=b"ACTG"):
    suffix = f"_{mate}" if mate else ""
    member = f"{run}{suffix}.fastq.gz"
    path = f"/vol1/fastq/{run}/{member}"
    name = (run + suffix).encode()
    body = compress(
        b"@" + name + b"\n" + bases + b"\n+\n" + b"I" * len(bases) + b"\n", mtime=0
    )
    archive.payloads[path] = body
    return member, path, body


def sequencing_archive(archive, count, *, paired=False, start=1):
    """Make an ENA filereport serving an archive that can grow during a test."""
    rows = []
    for index in range(start, start + count):
        run = run_number(index)
        files = [
            fastq(archive, run, mate=mate) for mate in ((1, 2) if paired else (None,))
        ]
        rows.append(
            {
                "run_accession": run,
                "experiment_accession": f"ERX{99000000 + index}",
                "sample_accession": f"SAMEA{99000000 + index}",
                "secondary_sample_accession": f"ERS{99000000 + index}",
                "study_accession": STUDY,
                "secondary_study_accession": "ERP990000",
                "library_layout": "PAIRED" if paired else "SINGLE",
                "experiment_title": f"Synthetic sample {index}",
                "fastq_ftp": ";".join(archive.url + path for _, path, _ in files),
                "fastq_bytes": ";".join(str(len(body)) for _, _, body in files),
                "fastq_md5": ";".join(
                    md5(body, usedforsecurity=False).hexdigest() for _, _, body in files
                ),
            }
        )

    def report(request):
        params = request.url.params
        assert params["result"] == "read_run" and params["format"] == "json"
        assert set(params["fields"].split(",")) >= {
            "run_accession",
            "fastq_md5",
            "fastq_ftp",
            "fastq_bytes",
        }
        return httpx.Response(
            200,
            json=[
                row
                for row in rows
                if params["accession"]
                in (
                    row["run_accession"],
                    row["study_accession"],
                )
            ],
        )

    archive.metadata_routes["GET", "www.ebi.ac.uk", "/ena/portal/api/filereport"] = (
        report
    )
    return rows


def gencode_archive(archive):
    host = "ftp.ebi.ac.uk"
    archive.body_hosts.add(host)
    archive.metadata_replies[
        "GET", "https://www.gencodegenes.org/human/releases.html"
    ] = httpx.Response(
        200,
        text="<table>"
        + "".join(
            f"<tr><td>February</td><td>{release}</td><td>human</td><td>reference</td><td>GRCh38.p14</td></tr>"
            for release in (47, 46)
        )
        + "</table>",
    )
    versions = {}
    for release, sequence in ((46, "ACGT"), (47, "ACGG")):
        annotation = f"gencode.v{release}.annotation.gtf.gz"
        files = {
            GENOME: f">chrFixture_v{release}\n{sequence}\n",
            annotation: f'chrFixture\tGENCODE\tgene\t1\t4\t.\t+\t.\tgene_id "v{release}";\n',
        }
        directory = f"/pub/databases/gencode/Gencode_human/release_{release}"
        checksums = []
        contents = {}
        for member, text in files.items():
            payload = compress(text.encode(), mtime=0)
            archive.payloads[f"{directory}/{member}"] = payload
            checksums.append(
                f"{md5(payload, usedforsecurity=False).hexdigest()}  {member}"
            )
            contents[member] = payload
        archive.metadata_replies["GET", f"https://{host}{directory}/MD5SUMS"] = (
            httpx.Response(
                200,
                text="\n".join(checksums),
            )
        )
        versions[release] = contents
    return versions


def invoke(cli, *args, state="success", **kwargs):
    code, result = cli(*args, **kwargs)
    assert result["status"] == state, result
    assert (code == 0) == (state == "success"), result
    return result


def project_cli(cli, project, **defaults):
    def run(*args, **kwargs):
        return invoke(cli, *args, "--project", project, **(defaults | kwargs))

    return run


def cold_storage(root, archive):
    return StorageService(
        cache=PrivateCache(root / "cache"),
        registrations=ExternalRegistry(root / "registrations.sqlite3"),
        transfer=TransferEngine(retries=0, body_opener=archive.open_body),
    )


def add_study(run):
    run("add", f"ena:{STUDY}", "--key", "reads", "--placement", "reads")


def add_reference(run, release, *, replace=False):
    if replace:
        run("binding", "delete", "reference")
        run("remove", "genome", "annotation")
    for key, member, output in (
        ("genome", GENOME, "reference/genome.fa.gz"),
        (
            "annotation",
            f"gencode.v{release}.annotation.gtf.gz",
            "reference/genes.gtf.gz",
        ),
    ):
        run(
            "add",
            f"gencode:v{release}",
            "--key",
            key,
            "--member",
            member,
            "--output",
            output,
        )
    run(
        "binding",
        "set",
        "reference",
        "ReferenceSet",
        "genome=genome",
        "annotation=annotation",
    )


def snapshot(project):
    return read_snapshot(project / "inputs.mona.json")


def read_members(definition):
    return {
        source.accession: item
        for item in definition.inputs
        for source in item.sources
        if source.provider == "ena"
    }


def verify_files(root, definition):
    assert all(
        Content.from_bytes((root / item.path).read_bytes()) == item.content
        for item in definition.inputs
    )
