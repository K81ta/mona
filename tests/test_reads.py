import httpx
import pytest

from mona.models import DataError, SpecError
from mona.providers import reads

MD5 = "ab" * 16


def client_for(handler):
    def respond(request):
        payload = handler(request)
        if isinstance(payload, int):
            return httpx.Response(payload)
        if isinstance(payload, str):
            return httpx.Response(200, text=payload)
        return httpx.Response(200, json=payload)

    class Client(httpx.Client):
        def send(self, *args, **kwargs):
            response = super().send(*args, **kwargs)
            return response.raise_for_status()

    return Client(transport=httpx.MockTransport(respond))


def row(run="SRR1", experiment="SRX1", **fields):
    return {"run_accession": run, "experiment_accession": experiment, **fields}


def pair(run="SRR1", experiment="SRX1"):
    return row(
        run,
        experiment,
        fastq_ftp="ftp://host/R1.fastq.gz;host/R2.fastq.gz",
        fastq_md5=f"{MD5};{MD5}",
        fastq_bytes="100;110",
    )


def test_geo_superseries_nested_deduplicated():
    soft = {
        (
            "GSE1",
            "self",
        ): "!Series_relation = SuperSeries of: GSE2\n!Series_relation = SubSeries of: GSE99",
        (
            "GSE1",
            "gsm",
        ): "^SAMPLE = GSM1\n!Sample_relation = SRA: https://host/?term=SRX1",
        ("GSE2", "self"): "!Series_relation = SuperSeries of: GSE1",
        (
            "GSE2",
            "gsm",
        ): "^SAMPLE = GSM1\n!Sample_relation = SRA: SRX1\n^SAMPLE = GSM2\n!Sample_relation = SRA: SRX2",
    }
    queries = []

    def handler(request):
        params = request.url.params
        if request.url.path.endswith("acc.cgi"):
            assert params["view"] == "brief" and params["form"] == "text"
            return soft[params["acc"], params["targ"]]
        queries.append(params["accession"])
        exp = params["accession"]
        return [pair(exp.replace("SRX", "SRR"), exp)]

    result = reads.resolve_reads(
        client_for(handler),
        "seq",
        {"accession": "GSE1", "format": "ena_fastq"},
    )
    assert queries == ["SRX1", "SRX2"]
    assert len(result["files"]) == 4
    assert result["files"][0] == {
        "filename": "R1.fastq.gz",
        "path": "seq/SRR1/R1.fastq.gz",
        "url": "https://host/R1.fastq.gz",
        "checksum": f"md5:{MD5}",
        "size_bytes": 100,
        "geo_sample": "GSM1",
        "experiment": "SRX1",
        "run": "SRR1",
    }


def test_gsm_excludes_siblings_and_series_accessions():
    def handler(request):
        params = request.url.params
        if request.url.path.endswith("acc.cgi"):
            assert params["targ"] == "self"
            return (
                "^SERIES = GSE2\n!Series_relation = SRA: SRX99\n^SAMPLE = GSM2\n"
                "!Sample_relation = SRA: SRX2\n^SAMPLE = GSM3\n!Sample_relation = SRA: SRX3"
            )
        assert params["accession"] == "SRX2"
        return [pair("SRR2", "SRX2")]

    result, _, _ = reads.search_reads(client_for(handler), "GSM2", "ena_fastq")
    assert result == [
        {
            "run": "SRR2",
            "archive": "ena",
            "format": "ena_fastq",
            "files": 2,
            "size_bytes": 210,
        }
    ]


@pytest.mark.parametrize(
    "accession",
    [
        "PRJNA1",
        "PRJEB1",
        "PRJDB1",
        "SAMN1",
        "SAMEA1",
        "SAMD1",
        "SRP1",
        "ERP1",
        "DRP1",
        "SRX1",
        "ERX1",
        "DRX1",
        "SRR1",
        "ERR1",
        "DRR1",
    ],
)
def test_direct_accessions(accession):
    def handler(request):
        assert request.url.params["accession"] == accession
        return [
            pair(
                accession if reads.RUN.fullmatch(accession) else "SRR1",
                accession if reads.EXPERIMENT.fullmatch(accession) else "SRX1",
            )
        ]

    rows, _, incomplete = reads.search_reads(client_for(handler), accession, "ena_fastq")
    assert rows[0]["files"] == 2
    assert not incomplete


def test_resolve_reports_every_missing_run():
    client = client_for(lambda req: [row("SRR2"), pair(), row("SRR3")])
    with pytest.raises(SpecError, match="SRR2, SRR3"):
        reads.resolve_reads(
            client, "seq", {"accession": "PRJNA1", "format": "ena_fastq"}
        )


@pytest.mark.parametrize(
    "overrides",
    [
        {"fastq_bytes": "1"},
        {"fastq_ftp": "host/f;"},
        {"fastq_md5": "bad;bad"},
        {"fastq_bytes": "-5;0"},
        {"fastq_ftp": "host/%2Fetc;host/f"},
    ],
)
def test_invalid_ena_metadata(overrides):
    with pytest.raises(DataError):
        reads.search_reads(
            client_for(lambda req: [pair() | overrides]), "SRR1", "ena_fastq"
        )


def test_filename_conflict():
    response = [pair() | {"fastq_ftp": "host/run1/r.gz;host/run2/r.gz"}]
    with pytest.raises(SpecError, match="Conflicting reads destination"):
        reads.resolve_reads(
            client_for(lambda req: response),
            "p",
            {"accession": "SRR1", "format": "ena_fastq"},
        )


def originals(run, unavailable=False):
    other = (
        '<SRAFile supertype="Original" filename="lost.bam" size="12" />'
        if unavailable
        else ""
    )
    return f"""<EXPERIMENT_PACKAGE_SET><RUN_SET><RUN accession="{run}"><SRAFiles>
    <SRAFile supertype="Primary ETL" filename="converted" size="20" />
    <SRAFile supertype="Original" filename="reads.fq.gz" size="42" md5="{MD5}">
      <Alternatives url="s3://sra-pub-src-14/{run}/reads.fq.gz.1" access_type="Use Cloud Data Delivery" />
    </SRAFile>{other}</SRAFiles></RUN><RUN accession="SRR999"><SRAFiles>
    <SRAFile supertype="Original" url="https://example.org/wrong" /></SRAFiles></RUN>
    </RUN_SET></EXPERIMENT_PACKAGE_SET>"""


@pytest.mark.parametrize("run", ["DRR1", "SRR1"])
def test_original_submitted_file_and_public_access(run):
    def handler(request):
        if request.url.path.endswith("filereport"):
            return [row(run)]
        if request.url.path.endswith("efetch.fcgi"):
            assert request.url.params["id"] == run
            return originals(run)
        assert (
            request.method == "HEAD"
            and request.url.host == "sra-pub-src-14.s3.amazonaws.com"
        )
        return 200

    file = reads.resolve_reads(
        client_for(handler), "p", {"accession": run, "format": "submitted"}
    )["files"][0]
    assert file["filename"] == "reads.fq.gz"
    assert file["url"].endswith("/reads.fq.gz.1")
    assert file["checksum"] == f"md5:{MD5}"


@pytest.mark.parametrize("http_status,other_missing", [(403, False), (200, True)])
def test_no_partial_or_paid_only_originals(http_status, other_missing):
    def handler(request):
        if request.method == "HEAD":
            return http_status
        if request.url.path.endswith("efetch.fcgi"):
            return originals("DRR1", other_missing)
        return [row("DRR1")]

    rows, messages, incomplete = reads.search_reads(client_for(handler), "DRR1", "submitted")
    assert not rows and incomplete
    assert "No public submitted files for: DRR1" in messages


def sdl(links, size=123):
    return {
        "result": [
            {
                "bundle": "SRR1",
                "status": 200,
                "files": [
                    {
                        "type": "sra",
                        "name": "SRR1",
                        "noqual": True,
                        "size": 1,
                        "locations": [{"link": "https://h/lite"}],
                    },
                    {
                        "type": "sra",
                        "name": "SRR1",
                        "size": size,
                        "md5": MD5,
                        "locations": links,
                    },
                ],
            }
        ]
    }


def test_signed_normalized_sdl_refreshed_and_checked(monkeypatch):
    def handler(request):
        if request.url.path.endswith("filereport"):
            return [row()]
        assert request.url.params["capability"] == "zqa:r"
        return sdl([{"link": "https://host/source?token=old"}])

    file = reads.resolve_reads(
        client_for(handler), "p", {"accession": "SRR1", "format": "sra"}
    )["files"][0]
    assert file["url"] == "sdl://SRR1"
    for size in (123, 999):
        uncached = client_for(
            lambda req, size=size: sdl(
                [{"link": "https://host/source?token=new"}], size
            )
        )
        with monkeypatch.context() as patch:
            patch.setattr(
                reads.httpx, "Client", lambda cached=uncached, **kwargs: cached
            )
            if size == 123:
                assert (
                    reads.fresh_sdl_url("SRR1", file) == "https://host/source?token=new"
                )
            else:
                with pytest.raises(DataError, match="no longer matches"):
                    reads.fresh_sdl_url("SRR1", file)


def test_sdl_picks_stable_anonymous_url():
    def handler(request):
        if request.url.path.endswith("filereport"):
            return [row()]
        return sdl(
            [
                {"link": "https://host/?ticket=1"},
                {"link": "https://a/paid", "payRequired": True},
                {"link": "https://a/identity", "ceRequired": True},
                {"link": "https://host/permanent"},
            ]
        )

    file = reads.resolve_reads(
        client_for(handler), "p", {"accession": "SRR1", "format": "sra"}
    )["files"][0]
    assert file["url"] == "https://host/permanent"


def test_shared_experiment_and_unresolved_geo_relationships():
    def handler(request):
        params = request.url.params
        if request.url.path.endswith("acc.cgi"):
            if params["targ"] == "self":
                return "^SERIES = GSE1"
            return (
                "^SAMPLE = GSM1\n!Sample_relation = SRA: SRX1\n"
                "^SAMPLE = GSM2\n!Sample_relation = SRA: SRX1"
            )
        assert params["accession"] == "SRX1"
        return [pair()]

    spec = {"accession": "GSE1", "format": "ena_fastq"}
    package = reads.resolve_reads(client_for(handler), "p", spec)
    assert len(package["files"]) == 2
    assert all("geo_sample" not in file for file in package["files"])

    def partial(request):
        if request.url.params.get("targ") == "gsm":
            return "^SAMPLE = GSM1\n!Sample_relation = SRA: SRX1 SRX2"
        if request.url.params.get("accession") == "SRX2":
            return []
        if request.url.params.get("accession") == "SRX1":
            return [row("SRR1"), row("SRR2")]
        return handler(request)

    with pytest.raises(SpecError, match=r"(?s)SRX2.*SRR1, SRR2"):
        reads.resolve_reads(client_for(partial), "p", spec)


@pytest.mark.parametrize("size", [0, 12])
def test_json_integer_ena_size(size):
    fields = {"fastq_ftp": "host/f", "fastq_md5": MD5, "fastq_bytes": size}
    result, _, _ = reads.search_reads(
        client_for(lambda req: [row(**fields)]), "SRR1", "ena_fastq"
    )
    assert result[0]["size_bytes"] == size


@pytest.mark.parametrize(
    "payload,field",
    [
        ({"result": [None]}, "result"),
        ({"result": [{"bundle": "SRR1", "status": []}]}, "status"),
        ({"result": [{"bundle": "SRR1", "status": 200, "files": {}}]}, "files"),
        ({"result": [{"bundle": "SRR1", "status": 200, "files": [None]}]}, "files"),
        (sdl(None), "locations"),
        (sdl([None]), "locations"),
        (sdl([{"link": 23}]), "location link"),
    ],
)
def test_malformed_sdl_command_exit(monkeypatch, capsys, payload, field):
    from mona import cli

    def handler(request):
        if request.url.path.endswith("filereport"):
            return [row()]
        return payload

    monkeypatch.setattr(cli, "MetadataClient", lambda **kw: client_for(handler))
    assert cli.main(["search", "reads", "SRR1", "--format", "sra"]) == 1
    error = capsys.readouterr().err
    assert field in error and "SRR1" in error and "Traceback" not in error


def test_malformed_ena_command_exit(monkeypatch, capsys):
    from mona import cli

    monkeypatch.setattr(
        cli,
        "MetadataClient",
        lambda **kw: client_for(lambda req: [row(fastq_bytes={})]),
    )
    assert cli.main(["search", "reads", "SRR1", "--format", "ena_fastq"]) == 1
    assert "fastq_bytes for SRR1" in capsys.readouterr().err


@pytest.mark.parametrize("format", ["submitted", "sra"])
def test_unavailable_http_responses_report_all_runs(format):
    def handler(request):
        if request.url.path.endswith("filereport"):
            return [row("SRR1"), row("SRR2")]
        return 404 if "SRR1" in str(request.url) else 410

    with pytest.raises(SpecError, match="SRR1, SRR2"):
        reads.resolve_reads(
            client_for(handler), "r", {"accession": "SRP1", "format": format}
        )


@pytest.mark.parametrize("format", ["submitted", "sra"])
def test_upstream_server_failure_exits_one(monkeypatch, capsys, format):
    from mona import cli

    def handler(request):
        return [row()] if request.url.path.endswith("filereport") else 503

    monkeypatch.setattr(cli, "MetadataClient", lambda **kw: client_for(handler))
    assert cli.main(["search", "reads", "SRR1", "--format", format]) == 1
    assert "503" in capsys.readouterr().err

@pytest.mark.parametrize("filtered", [True, False])
def test_search_reports_partial_study_without_hiding_rows(monkeypatch, capsys, filtered):
    from mona import cli

    def handler(request):
        if request.url.path.endswith("filereport"):
            return [pair(), row("ERR2")]
        return 404

    monkeypatch.setattr(cli, "MetadataClient", lambda **kw: client_for(handler))
    args = ["search", "reads", "SRP1"]
    if filtered:
        args.extend(["--format", "ena_fastq"])
    assert cli.main(args) == (2 if filtered else 0)
    captured = capsys.readouterr()
    assert "SRR1\tena\tena_fastq\t2\t210" in captured.out
    assert "ena_fastq: 2 known run(s), 1 available, 1 missing" in captured.err
    assert "No public ena_fastq files for: ERR2" in captured.err


def test_files_without_published_digest_remain_resolvable():
    client = client_for(lambda req: [pair() | {"fastq_md5": "", "fastq_bytes": ""}])
    package = reads.resolve_reads(client, "sample", {"accession": "SRR1", "format": "ena_fastq"})
    assert len(package["files"]) == 2
    assert all("checksum" not in file and "size_bytes" not in file for file in package["files"])
