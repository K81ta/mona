"""Run the published Quickstart against an isolated loopback archive."""

import re
import shlex
import shutil
from gzip import compress
from hashlib import sha256
from pathlib import Path

import httpx
import pytest

from mona.core.intent import read_intent
from mona.core.snapshot import read_snapshot


def test_quickstart_uses_one_body_then_restores_entirely_offline(
    tmp_path,
    mona_cli,
    mona_origin,
    monkeypatch,
):
    quickstart = Path(__file__).resolve().parents[2] / "docs/getting-started/index.md"
    examples = re.findall(r"```sh\n(.*?)\n```", quickstart.read_text(), re.DOTALL)
    assert len(examples) == 2
    body = compress(b">chrM\nACGT\n", mtime=0)
    remote_path = "/goldenPath/hg38/chromosomes/chrM.fa.gz"
    mona_origin.payloads[remote_path] = body
    commands = "\n".join(examples).replace("\\\n", "")
    commands = commands.replace("https://hgdownload.soe.ucsc.edu", mona_origin.url)
    expected_digest = re.search(r"--sha256 ([a-f0-9]{64})", commands).group(1)
    commands = commands.replace(expected_digest, sha256(body).hexdigest())

    monkeypatch.chdir(tmp_path)
    results = {}
    for line in commands.splitlines():
        command, *args = shlex.split(line)
        if command == "cd":
            monkeypatch.chdir(args[0])
        elif command == "mkdir":
            Path(args[0]).mkdir()
        elif command == "cp":
            shutil.copy(args[0], args[1])
        else:
            assert command == "mona"
            if args[0] == "restore":
                assert [path.name for path in Path.cwd().iterdir()] == [
                    "inputs.mona.json"
                ]
                requests_before_restore = mona_origin.metadata_calls.copy()
            status, result = mona_cli(*args)
            assert (status, result["status"]) == (0, "success"), result
            results[args[0]] = result

    assert results["plan"]["summary"]["new_download_bytes"] == len(body)
    assert results["sync"]["summary"]["received_bytes"] == len(body)
    assert results["restore"]["summary"]["received_bytes"] == 0
    assert results["verify"]["summary"]["completeness"]["integrity"] == "complete"
    assert mona_origin.body_calls == {remote_path: 1}
    assert mona_origin.metadata_calls == requests_before_restore
    assert set(mona_origin.metadata_calls) == {("HEAD", mona_origin.url + remote_path)}
    definition = read_snapshot(tmp_path / "study/inputs.mona.json")
    assert (
        results["list"]["details"]["items"][0]["snapshot_id"] == definition.snapshot_id
    )
    assert (tmp_path / "shared/reference/chrM.fa.gz").read_bytes() == body
    assert not (tmp_path / "shared/mona.toml").exists()


@pytest.mark.parametrize(
    ("accession", "provider"),
    [
        ("GCF_000001405.40", "ncbi_refseq"),
        ("GCA_000001405.29", "ncbi_genbank"),
    ],
)
def test_naked_assembly_accession_search_and_add_use_registered_provider(
    accession,
    provider,
    tmp_path,
    mona_cli,
    mona_origin,
):
    report_url = (
        "https://api.ncbi.nlm.nih.gov/datasets/v2/genome"
        f"/accession/{accession}/dataset_report"
    )
    parent = f"https://ftp.ncbi.nlm.nih.gov/genomes/all/{accession[:3]}/000/001/405/"
    directory = f"{accession}_GRCh38.p14/"
    member = f"{accession}_GRCh38.p14_genomic.fna.gz"
    mona_origin.metadata_replies.update(
        {
            ("GET", report_url): httpx.Response(
                200,
                json={
                    "reports": [
                        {
                            "accession": accession,
                            "organism": {
                                "tax_id": 9606,
                                "organism_name": "Homo sapiens",
                            },
                            "assembly_info": {"assembly_name": "GRCh38.p14"},
                        }
                    ]
                },
            ),
            ("GET", parent): httpx.Response(
                200, text=f'<a href="{directory}">assembly</a>'
            ),
            ("GET", parent + directory): httpx.Response(
                200, text=f'<a href="{member}">FASTA</a>'
            ),
            ("HEAD", parent + directory + member): httpx.Response(
                200, headers={"Content-Length": "42"}
            ),
        }
    )
    # Metadata routing ignores API filter parameters while returning the matching report.
    mona_origin.metadata_routes[
        (
            "GET",
            "api.ncbi.nlm.nih.gov",
            f"/datasets/v2/genome/accession/{accession}/dataset_report",
        )
    ] = lambda _: mona_origin.metadata_replies["GET", report_url]
    exit_code, searched = mona_cli("search", accession, "--member", member)
    assert (exit_code, searched["status"]) == (0, "success"), searched
    (result,) = searched["details"]["items"]
    assert (result["provider"], result["accession"], result["member"]) == (
        provider,
        accession,
        member,
    )

    assert mona_cli("init", tmp_path)[0] == 0
    assert mona_cli("add", accession, "--member", member, "--project", tmp_path)[0] == 0
    (request,) = read_intent(tmp_path / "mona.toml").requests
    assert (request.provider, request.accession, request.members) == (
        provider,
        accession,
        (member,),
    )
    assert not mona_origin.body_calls


def test_analysis_guide_registers_private_bytes_for_exact_placement(
    tmp_path,
    mona_cli,
    monkeypatch,
):
    project = tmp_path / "analysis"
    assert mona_cli("init", project)[0] == 0
    monkeypatch.chdir(project)
    for filename, role, sequence in (
        ("mate1.fastq", "mate1", "AC"),
        ("mate2.fastq", "mate2", "GT"),
    ):
        Path(filename).write_text(f"@{role}\n{sequence}\n+\nII\n")
        assert mona_cli("add", f"local:{filename}", "--key", role)[0] == 0
    commands = (
        ("selection", "create", "pilot", "request:mate1", "request:mate2"),
        ("bind", "set", "read_pair", "Pair", "R1=request:mate1", "R2=request:mate2"),
        ("bind", "set", "run_a", "Run", "pair=read_pair"),
        ("bind", "set", "sample_a", "Sample", "run=run_a", "--sample-key", "sample-a"),
        ("sync", "--offline"),
        ("list", "--selection", "pilot", "--output", "pilot-tables"),
        ("snapshot", "create", "frozen.mona.json", "--selection", "pilot"),
        ("register", "mate1.fastq", "mate2.fastq"),
        (
            "materialize",
            "frozen.mona.json",
            "--target",
            "frozen-data",
            "--exact",
            "--offline",
        ),
        ("verify", "frozen.mona.json", "--target", "frozen-data", "--offline"),
        ("capture", "analysis.mona.json", "--selection", "pilot", "--offline"),
    )
    for command in commands:
        code, result = mona_cli(*command)
        assert (code, result["status"]) == (0, "success"), result
    assert (project / "analysis.listing/binding_edges.tsv").is_file()
    assert read_snapshot(project / "frozen.mona.json") == read_snapshot(
        project / "analysis.mona.json"
    )
    for filename in ("mate1.fastq", "mate2.fastq"):
        assert (project / "frozen-data" / filename).read_bytes() == (
            project / filename
        ).read_bytes()


def test_repair_guide_preserves_changed_bytes_and_the_existing_pin(
    tmp_path,
    mona_cli,
    mona_origin,
    monkeypatch,
):
    guide = (
        Path(__file__).resolve().parents[2] / "docs/guides/restoring-and-verifying.md"
    )
    repair_section = guide.read_text().split(
        "## Repair a placed file that has changed", 1
    )[1]
    commands = re.search(r"```sh\n(.*?)\n```", repair_section, re.DOTALL).group(1)
    project = tmp_path / "study"
    assert mona_cli("init", project)[0] == 0
    monkeypatch.chdir(project)
    good = b"pinned compressed bytes"
    changed = b"changed compressed bytes"
    origin_path = "/chrM.fa.gz"
    mona_origin.payloads[origin_path] = good
    placed = Path("reference/chrM.fa.gz")
    assert (
        mona_cli(
            "add",
            mona_origin.url + origin_path,
            "--key",
            "mitochondria",
            "--output",
            placed,
            "--sha256",
            sha256(good).hexdigest(),
        )[0]
        == 0
    )
    assert mona_cli("sync", "--max-download-bytes", len(good))[0] == 0
    initial = Path("inputs.mona.json").read_bytes()
    backup = Path("backup/changed.fa.gz")
    backup.parent.mkdir()
    Path("reference/known-good.fa.gz").write_bytes(good)
    placed.write_bytes(changed)
    body_calls = mona_origin.body_calls.copy()
    metadata_calls = mona_origin.metadata_calls.copy()

    for line, expected_code in zip(
        commands.replace("\\\n", "").splitlines(), (1, 0, 0, 0), strict=True
    ):
        program, *args = shlex.split(line)
        assert program == "mona"
        code, result = mona_cli(*args)
        assert code == expected_code, result
        if expected_code == 1:
            row = next(
                item for item in result["details"]["items"] if "measured" in item
            )
            assert row["expected"]["sha256"] == sha256(good).hexdigest()
            assert row["measured"]["sha256"] == sha256(changed).hexdigest()
        if "--dry-run" in args:
            assert result["summary"]["expected_additional_bytes"] == len(good)
            assert not backup.exists()
            assert placed.read_bytes() == changed

    assert backup.read_bytes() == changed
    assert placed.read_bytes() == good
    assert Path("inputs.mona.json").read_bytes() == initial
    assert mona_origin.body_calls == body_calls
    assert mona_origin.metadata_calls == metadata_calls


def test_standalone_guide_verifies_external_id_before_placement(
    tmp_path,
    mona_cli,
    mona_origin,
    monkeypatch,
):
    body = b"portable public bytes"
    origin_path = "/portable"
    public = mona_origin.url + origin_path
    mona_origin.payloads[origin_path] = body
    project = tmp_path / "study"
    assert mona_cli("init", project)[0] == 0
    assert mona_cli("--project", project, "add", public)[0] == 0
    assert (
        mona_cli("--project", project, "sync", "--max-download-bytes", len(body))[0]
        == 0
    )
    shared = tmp_path / "shared"
    shared.mkdir()
    definition = shared / "paper.mona.json"
    shutil.copyfile(project / "inputs.mona.json", definition)
    monkeypatch.chdir(shared)
    expected_id = read_snapshot(definition).snapshot_id
    other_id = "snapshot:sha256:" + ("0" * 64)
    code, result = mona_cli(
        "restore",
        definition.name,
        "--target",
        "restored",
        "--expected-snapshot-id",
        other_id,
        "--offline",
    )
    assert code == 1 and result["diagnostics"][0]["code"] == "invalid_snapshot"
    assert not Path("restored").exists()
    for operation, flags in (
        ("plan", ("--operation", "restore")),
        ("restore", ()),
        ("verify", ()),
    ):
        code, result = mona_cli(
            operation,
            definition.name,
            *flags,
            "--target",
            "restored",
            "--expected-snapshot-id",
            expected_id,
            "--offline",
        )
        assert (code, result["status"]) == (0, "success"), result
    assert (shared / "restored/portable").read_bytes() == body
    assert not (shared / "restored/mona.toml").exists()
    assert mona_origin.body_calls == {origin_path: 1}
