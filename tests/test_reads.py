import hashlib
from csv import DictReader

import httpx
import pytest

from mona.http import MetadataClient
from mona.models import DataError, read_manifest
from mona.planner import expand_source, parse_source
from mona.providers import LocatedSource, ProviderClient, reads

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
        sample_accession="SRS1",
        fastq_ftp="ftp://host/R1.fastq.gz;host/R2.fastq.gz",
        fastq_md5=f"{MD5};{MD5}",
        fastq_bytes="100;110",
    )


def declarations(provider, source, **options):
    return expand_source(parse_source(source), client=provider, diagnostic=pytest.fail, **options)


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

    result = declarations(ProviderClient(client_for(handler)), "reads:GSE1")
    assert queries == ["SRX1", "SRX2"]
    assert len(result) == 4
    assert result[0]["source"] == {
        "kind": "reads",
        "distribution": "ena_fastq",
        "member": "R1.fastq.gz",
        "archive": "ena",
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
    assert result == [{"accession": "GSM2", "run": "SRR2", "experiment": "SRX2", "sample": "SRS1",
                       "geo_sample": "GSM2", "archive": "ena", "distribution": "ena_fastq", "file": member,
                       "size_bytes": size, "checksum": f"md5:{MD5}", "status": "ok"}
                      for member, size in [("R1.fastq.gz", 100), ("R2.fastq.gz", 110)]]


def test_search_reports_every_missing_run():
    client = client_for(lambda req: [row("SRR2"), pair(), row("SRR3")])
    rows, diagnostics, incomplete = reads.search_reads(client, "PRJNA1")
    assert [row["run"] for row in rows if row["status"] == "unavailable"] == ["SRR2", "SRR3"]
    assert diagnostics == ["No public ena_fastq files for: SRR2, SRR3"]
    assert incomplete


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
    with pytest.raises(DataError, match="Conflicting reads members"):
        reads.search_reads(client_for(lambda req: response), "SRR1")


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
            return []
        if request.url.path.endswith("efetch.fcgi"):
            assert request.url.params["id"] == run
            return originals(run)
        assert (
            request.method == "HEAD"
            and request.url.host == "sra-pub-src-14.s3.amazonaws.com"
        )
        return 200

    provider = ProviderClient(client_for(handler))
    entry, = declarations(provider, f"reads:{run}@submitted")
    file = entry["source"]
    assert file == {"kind": "reads", "archive": "ncbi", "run": run, "distribution": "submitted",
                    "member": "reads.fq.gz"}
    location = provider.locate_source(file)
    assert location.url.endswith("/reads.fq.gz.1")
    assert (location.size_bytes, location.checksum) == (42, f"md5:{MD5}")


@pytest.mark.parametrize("http_status,other_missing", [(403, False), (200, True)])
def test_no_partial_or_paid_only_originals(http_status, other_missing):
    def handler(request):
        if request.method == "HEAD":
            return http_status
        if request.url.path.endswith("efetch.fcgi"):
            return originals("DRR1", other_missing)
        return [row("DRR1")]

    rows, messages, incomplete = reads.search_reads(client_for(handler), "DRR1", "submitted")
    assert [row["status"] for row in rows] == ["unavailable"] and incomplete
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


def test_signed_normalized_sdl_is_located_fresh_by_exact_identity():
    requests = []

    def handler(request):
        if request.url.path.endswith("filereport"):
            return [row()]
        params = request.url.params
        assert params["capability"] == "zqa:r" and params["filetype"] == "sra"
        assert "accept-charges" not in params
        if params.get("meta-only") == "yes":
            requests.append("metadata")
            payload = sdl([])
            for file in payload["result"][0]["files"]:
                del file["locations"]
            return payload
        requests.append("location")
        return sdl([{"link": "https://host/source?token=old"}])

    provider = ProviderClient(client_for(handler))
    entry, = declarations(provider, "reads:SRR1@sra")
    source = entry["source"]
    assert source == {"kind": "reads", "archive": "ncbi", "run": "SRR1", "distribution": "sra", "member": "SRR1"}
    assert requests == ["metadata", "location"]
    for size in (123, 999):
        uncached = client_for(
            lambda req, size=size: sdl(
                [{"link": "https://host/source?token=new"}], size
            )
        )
        provider = ProviderClient(uncached)
        location = provider.locate_source(source)
        assert location == LocatedSource("https://host/source?token=new", size, f"md5:{MD5}")
        assert "token" not in repr(location)
        with pytest.raises(DataError, match="no unique public location"):
            provider.locate_source(source | {"member": "SRR1.sra"})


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

    provider = ProviderClient(client_for(handler))
    entry, = declarations(provider, "reads:SRR1@sra")
    file = entry["source"]
    assert "url" not in file
    assert provider.locate_source(file) == LocatedSource("https://host/permanent", 123, f"md5:{MD5}")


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

    spec = {"accession": "GSE1", "distribution": "ena_fastq"}
    rows, _, _ = reads.search_reads(client_for(handler), spec["accession"], spec["distribution"])
    assert len(rows) == 2
    assert all("geo_sample" not in file for file in rows)

    def partial(request):
        if request.url.params.get("targ") == "gsm":
            return "^SAMPLE = GSM1\n!Sample_relation = SRA: SRX1 SRX2"
        if request.url.params.get("accession") == "SRX2":
            return []
        if request.url.params.get("accession") == "SRX1":
            return [row("SRR1"), row("SRR2")]
        return handler(request)

    rows, diagnostics, incomplete = reads.search_reads(client_for(partial), "GSE1")
    assert [row["run"] for row in rows if row["status"] == "unavailable"] == ["SRR1", "SRR2"]
    assert diagnostics == ["No public runs for: SRX2", "No public ena_fastq files for: SRR1, SRR2"]
    assert incomplete


@pytest.mark.parametrize("size", [0, 12])
def test_json_integer_ena_size(size):
    fields = {"fastq_ftp": "host/f", "fastq_md5": MD5, "fastq_bytes": size}
    result, _, _ = reads.search_reads(
        client_for(lambda req: [row(**fields)]), "SRR1", "ena_fastq"
    )
    assert result[0]["size_bytes"] == size


def test_no_public_runs_is_distinct_from_unavailable_distribution(monkeypatch, capsys):
    from mona import cli

    monkeypatch.setattr(cli, "MetadataClient", lambda **kw: client_for(lambda request: []))
    assert cli.main(["search", "reads:SRP1@submitted"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "No public runs for: SRP1" in captured.err


def test_non_soft_geo_response_is_invalid():
    with pytest.raises(DataError, match="Invalid GEO record for GSE1"):
        reads.search_reads(client_for(lambda request: "<html>Error page</html>"), "GSE1")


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
    assert cli.main(["search", "reads:SRR1@sra"]) == 1
    error = capsys.readouterr().err
    assert field in error and "SRR1" in error and "Traceback" not in error


@pytest.mark.parametrize("field,value", [
    ("fastq_bytes", {}),
    ("fastq_ftp", ["https://host/R1.fq?signature=private"]),
])
def test_malformed_ena_command_exit(monkeypatch, capsys, field, value):
    from mona import cli

    malformed = row(**{field: value})
    monkeypatch.setattr(
        cli,
        "MetadataClient",
        lambda **kw: client_for(lambda req: [malformed]),
    )
    assert cli.main(["search", "reads:SRR1@ena_fastq"]) == 1
    error = capsys.readouterr().err
    assert f"{field} for SRR1" in error
    assert "signature=private" not in error


@pytest.mark.parametrize("distribution", ["submitted", "sra"])
def test_valid_unavailable_responses_report_all_runs(distribution):
    def handler(request):
        if request.url.path.endswith("filereport"):
            return [row("SRR1"), row("SRR2")]
        if distribution == "submitted":
            return "<EXPERIMENT_PACKAGE_SET/>"
        run = request.url.params["acc"]
        return {"result": [{"bundle": run, "status": 404 if run == "SRR1" else 410}]}

    rows, diagnostics, incomplete = reads.search_reads(client_for(handler), "SRP1", distribution)
    assert [(row["run"], row["status"]) for row in rows] == [("SRR1", "unavailable"), ("SRR2", "unavailable")]
    assert diagnostics == [f"No public {distribution} files for: SRR1, SRR2"]
    assert incomplete


@pytest.mark.parametrize("distribution", ["ena_fastq", "submitted", "sra"])
@pytest.mark.parametrize("status", [404, 503])
def test_upstream_catalog_failure_exits_one(monkeypatch, capsys, distribution, status):
    from mona import cli

    def handler(request):
        return [row()] if distribution != "ena_fastq" and request.url.path.endswith("filereport") else status

    monkeypatch.setattr(cli, "MetadataClient", lambda **kw: client_for(handler))
    assert cli.main(["search", f"reads:SRR1@{distribution}"]) == 1
    assert str(status) in capsys.readouterr().err

def test_search_round_trip_for_single_run(tmp_path, monkeypatch, capsys):
    from mona import cli

    monkeypatch.setattr(cli, "MetadataClient", lambda **kw: client_for(lambda request: [pair()]))
    monkeypatch.chdir(tmp_path)
    assert cli.main(["search", "reads:SRR1"]) == 0
    output = capsys.readouterr()
    assert output.err == ""
    rows = list(DictReader(output.out.splitlines(), delimiter="\t"))
    assert {record["file"] for record in rows} == {"R1.fastq.gz", "R2.fastq.gz"}
    expected = {"base.fq": {"kind": "local"}}
    assert cli.main(["add", "base.fq"]) == 0
    for record in rows:
        member = record["file"]
        assert record["source"] == "reads:SRR1@ena_fastq"
        assert record["checksum"] == f"md5:{MD5}"
        assert record["status"] == "ok"
        selection = [record["source"], "--file", member]
        assert cli.main(["add", *selection, "--out", member]) == 0
        assert cli.main(["replace", "base.fq", *selection]) == 0
        source = {"kind": "reads", "archive": "ena", "distribution": "ena_fastq", "run": "SRR1", "member": member}
        expected.update({member: source, "base.fq": source})
        assert read_manifest(tmp_path / "mona.toml") == expected


@pytest.mark.parametrize("qualifier", ["", "@ena_fastq"])
def test_partial_geo_search_reports_unavailable_and_round_trips_valid_files(tmp_path, monkeypatch, capsys, qualifier):
    from mona import cli

    soft = {
        "self": "!Series_sample_id = GSM1\n!Series_sample_id = GSM2",
        "gsm": "^SAMPLE = GSM1\n!Sample_relation = SRA: SRX1\n^SAMPLE = GSM2\n!Sample_relation = SRA: SRX2",
    }

    def handler(request):
        params = request.url.params
        if request.url.path.endswith("acc.cgi"):
            assert params["acc"] == "GSE1"
            return soft[params["targ"]]
        assert request.url.path.endswith("filereport")
        return {
            "SRX1": [pair()], "SRX2": [row("ERR2", "SRX2")], "SRR1": [pair()],
        }[params["accession"]]

    monkeypatch.setattr(cli, "MetadataClient", lambda **kw: client_for(handler))
    monkeypatch.chdir(tmp_path)
    target = f"reads:GSE1{qualifier}"
    assert cli.main(["search", target]) == 2
    captured = capsys.readouterr()
    rows = list(DictReader(captured.out.splitlines(), delimiter="\t"))
    assert {record["file"] for record in rows} == {"SRR1/R1.fastq.gz", "SRR1/R2.fastq.gz"}
    assert {record["source"] for record in rows} == {"reads:SRR1@ena_fastq"}
    assert {record["status"] for record in rows} == {"ok"}
    assert "ERR2" not in captured.out
    assert "ERR2" in captured.err
    assert cli.main(["add", target]) == 2
    assert not (tmp_path / "mona.toml").exists()
    capsys.readouterr()

    options = ["--file", "SRR1/R1.fastq.gz", "--glob", "R2.fastq.gz"]
    assert cli.main(["search", target, *options]) == 0
    assert list(DictReader(capsys.readouterr().out.splitlines(), delimiter="\t")) == rows
    assert cli.main(["add", target, *options, "--out-dir", "geo"]) == 0
    assert cli.main(["add", "base.fq"]) == 0
    expected = {"geo/" + record["file"]: {
        "kind": "reads", "archive": "ena", "distribution": "ena_fastq", "run": "SRR1",
        "member": record["file"].split("/", 1)[1],
    } for record in rows}
    for record in rows:
        path = record["file"]
        selection = [record["source"], "--file", path]
        assert cli.main(["add", *selection, "--out", f"roundtrip/{path}"]) == 0
        assert cli.main(["replace", "base.fq", *selection]) == 0
        source = expected[f"geo/{path}"]
        expected.update({f"roundtrip/{path}": source, "base.fq": source})
        assert read_manifest(tmp_path / "mona.toml") == expected


def test_files_without_published_digest_remain_resolvable():
    client = client_for(lambda req: [pair() | {"fastq_md5": "", "fastq_bytes": ""}])
    entries = declarations(ProviderClient(client), "reads:SRR1")
    assert len(entries) == 2
    assert all("checksum" not in entry["source"] and "size_bytes" not in entry["source"] for entry in entries)
    assert reads.locate_read(client, entries[0]["source"]) == LocatedSource("https://host/R1.fastq.gz")


def test_ena_retains_unpaired_and_renewal_matches_member_after_reorder():
    requests = []
    first_md5, second_md5, extra_md5 = "a" * 32, "b" * 32, "c" * 32

    def handler(request):
        params = request.url.params
        assert params["result"] == "read_run"
        assert set(params["fields"].split(",")) == {*reads.IDS, "fastq_ftp", "fastq_md5", "fastq_bytes"}
        assert request.url.path.endswith("filereport")
        requests.append(params["accession"])
        if params["accession"] == "SRP1":
            return [row(fastq_ftp="host/old/R1.fq.gz;host/R2.fq.gz;host/unpaired.fq.gz",
                        fastq_md5=f"{first_md5};{second_md5};{extra_md5}", fastq_bytes="0;11;22")]
        assert params["accession"] == "SRR1"
        return [row(fastq_ftp="host/unpaired.fq.gz;host/R2.fq.gz;host/moved/R1.fq.gz",
                    fastq_md5=f"{extra_md5};{second_md5};{first_md5}", fastq_bytes="22;11;0")]

    provider = ProviderClient(client_for(handler))
    entries = declarations(provider, "reads:SRP1")
    sources = [entry["source"] for entry in entries]
    assert [s["member"] for s in sources] == ["R1.fq.gz", "R2.fq.gz", "unpaired.fq.gz"]
    assert "url" not in sources[0]
    assert provider.locate_source(sources[0]) == LocatedSource("https://host/moved/R1.fq.gz", 0, f"md5:{first_md5}")
    assert requests == ["SRP1", "SRR1"]


@pytest.mark.parametrize("command", [["sync"], ["sync", "--update"]])
def test_ena_verifies_each_paired_member_after_catalogue_reorder(command, tmp_path, monkeypatch, capsys):
    from mona import cli, fetcher, operations

    members = ["R1.fastq.gz", "R2.fastq.gz"]
    destination = [tmp_path / "data" / "SRR1" / member for member in members]
    expected = dict(zip(members, [b"first", b"other"], strict=True))
    actual = expected.copy()
    transfers = []

    def catalogue(request):
        accession = request.url.params["accession"]
        if accession == "SRP1":
            order, token, directory = members, "declaration-secret", "old"
        else:
            assert accession == "SRR1"
            order, token, directory = list(reversed(members)), "renewed-secret", "moved"
        return httpx.Response(200, json=[row(
            fastq_ftp=";".join(f"host/{directory}/{member}?token={token}" for member in order),
            fastq_md5=";".join(hashlib.md5(expected[member], usedforsecurity=False).hexdigest() for member in order),
            fastq_bytes=";".join(str(len(expected[member])) for member in order),
        )])

    def transfer(request):
        assert request.url.host == "host" and request.url.path.startswith("/moved/")
        assert request.url.params["token"] == "renewed-secret"
        member = request.url.path.rsplit("/", 1)[1]
        transfers.append(member)
        return httpx.Response(200, stream=httpx.ByteStream(actual[member]))

    def metadata_client(**options):
        return MetadataClient(transport=httpx.MockTransport(catalogue), **options)

    monkeypatch.setattr(cli, "MetadataClient", metadata_client)
    monkeypatch.setattr(operations, "MetadataClient", metadata_client)
    monkeypatch.setattr(fetcher, "_http_client", lambda *args, **kwargs: httpx.Client(
        transport=httpx.MockTransport(transfer),
    ))
    prefix = ["--project", str(tmp_path)]
    assert cli.main([*prefix, "add", "reads:SRP1", "--out-dir", "data"]) == 0
    actual[members[1]] = b"wrong"
    second = destination[1].relative_to(tmp_path).as_posix()
    assert cli.main([*prefix, *command, second]) == 1
    assert not destination[1].exists()
    assert transfers == [members[1]]
    assert not (tmp_path / "mona.lock").exists()
    actual[members[1]] = expected[members[1]]
    transfers.clear()
    assert cli.main([*prefix, *command]) == 0
    assert sorted(transfers) == members
    assert [path.read_bytes() for path in destination] == list(expected.values())

    lock = tmp_path / "mona.lock"
    previous = lock.read_bytes()
    destination[1].unlink()
    actual[members[1]] = b"wrong"
    assert cli.main([*prefix, "sync", "--update", second]) == 1
    assert not destination[1].exists()
    assert transfers[-1] == members[1]
    assert lock.read_bytes() == previous
    assert not list(tmp_path.rglob(".mona-stage-*"))

    output = capsys.readouterr()
    assert "checksum mismatch" in output.err.lower()
    manifest = (tmp_path / "mona.toml").read_text()
    assert "checksum" not in manifest and "url" not in manifest
    for token in ("declaration-secret", "renewed-secret"):
        assert token not in output.out + output.err + manifest
        assert token.encode() not in previous


def test_ena_transient_url_is_omitted_and_renewed_without_reresolving_study():
    requests = []

    def handler(request):
        accession = request.url.params["accession"]
        requests.append(accession)
        if accession == "SRP1":
            return [row(fastq_ftp="http://host/R1.fq.gz?token=old")]
        assert accession == "SRR1"
        return [row(fastq_ftp="http://host/unrelated.fq.gz;http://host/R1.fq.gz?token=new")]

    provider = ProviderClient(client_for(handler))
    entry, = declarations(provider, "reads:SRP1")
    assert "url" not in entry["source"]
    assert provider.locate_source(entry["source"]) == LocatedSource("https://host/R1.fq.gz?token=new")
    assert requests == ["SRP1", "SRR1"]


@pytest.mark.parametrize("distribution,prefix,filename", [
    ("submitted", "submitted", "reads.bam"), ("sra", "sra", "SRR1.sra"),
])
def test_ena_exact_nested_member_is_resolved_fresh_without_fallback(distribution, prefix, filename):
    file_reports = [
        [row(**{f"{prefix}_ftp": f"old.example/vol1/run/SRR1/lane/{filename}"})],
        [row(**{f"{prefix}_ftp": f"new.example/other/SRR1/wrong/{filename};"
                                 f"new.example/moved/SRR1/lane/{filename}"})],
        [row(**{f"{prefix}_ftp": f"new.example/other/SRR1/wrong/{filename}"})],
        [row(**{f"{prefix}_ftp": f"one.example/vol1/run/SRR1/lane/{filename};"
                                 f"two.example/vol1/run/SRR1/lane/{filename}"})],
    ]
    requests = []

    def handler(request):
        requests.append(request)
        assert request.url.host == "www.ebi.ac.uk" and request.url.path.endswith("filereport")
        assert request.url.params["accession"] == "SRR1"
        return httpx.Response(200, json=file_reports.pop(0))

    with MetadataClient(transport=httpx.MockTransport(handler)) as client:
        provider = ProviderClient(client)
        entry, = declarations(provider, f"reads:SRR1@{distribution}", out_dir="reads")
        source = entry["source"]
        assert source == {"kind": "reads", "archive": "ena", "run": "SRR1", "distribution": distribution,
                          "member": f"lane/{filename}"}
        assert entry["out"] == f"reads/SRR1/lane/{filename}"
        # The same request URL was already read and cached during registration.
        assert provider.locate_source(source) == LocatedSource(f"https://new.example/moved/SRR1/lane/{filename}")
        with pytest.raises(DataError, match="no unique public location"):
            provider.locate_source(source)
        with pytest.raises(DataError, match="no unique public location"):
            provider.locate_source(source)
    assert len(requests) == 4


def test_normalized_sra_rejects_ena_lite_and_filters_expired_sdl_locations():
    def handler(request):
        if request.url.path.endswith("filereport"):
            return [row(sra_ftp="host/sralite/SRR1.sra", sra_bytes="1", sra_md5=MD5)]
        links = [
            {"link": "https://a/expired", "expirationDate": "2000-01-01T00:00:00Z"},
            {"link": "https://a/expired?Expires=1"},
            {"link": "https://a/expensive", "payRequired": True},
            {"link": "https://a/cold", "rehydrationRequired": True},
            {"link": "https://a/private", "encryptedForProjectId": 0},
            {"link": "https://host/valid?token=new"},
        ]
        return sdl(links)

    provider = ProviderClient(client_for(handler))
    file, = declarations(provider, "reads:SRR1@sra")
    source = file["source"]
    assert source["archive"] == "ncbi" and "url" not in source
    assert provider.locate_source(source) == LocatedSource("https://host/valid?token=new", 123, f"md5:{MD5}")


def test_metadata_only_sdl_skips_location_lookup_when_run_is_not_public_normalized():
    def handler(request):
        if request.url.path.endswith("filereport"):
            return [row()]
        assert request.url.params["meta-only"] == "yes"
        payload = sdl([])
        payload["result"][0]["files"][1]["object"] = "sragap|SRR1"
        return payload

    rows, diagnostics, incomplete = reads.search_reads(client_for(handler), "SRR1", "sra")
    assert [(row["run"], row["status"]) for row in rows] == [("SRR1", "unavailable")]
    assert diagnostics == ["No public sra files for: SRR1"]
    assert incomplete


@pytest.mark.parametrize("command", ["search", "add"])
@pytest.mark.parametrize("ena_fields,requested_runs,reason", [
    ({"submitted_ftp": "host/R1.fq;host/R2.fq", "submitted_bytes": "10"}, [],
     "Incomplete ENA submitted metadata for SRR1"),
    ({}, ["SRR1"], "NCBI run lookup failed for SRR1"),
])
def test_malformed_distribution_stops_further_requests(
    command, ena_fields, requested_runs, reason, monkeypatch, tmp_path, capsys
):
    from mona import cli

    catalogue = [row(f"SRR{i}") for i in range(1, 21)]
    catalogue[0].update(ena_fields)
    efetch_runs = []

    def handler(request):
        if request.url.path.endswith("filereport"):
            return catalogue
        assert request.url.path.endswith("efetch.fcgi")
        efetch_runs.append(request.url.params["id"])
        return "<ERROR>Failed to read https://host/source?signature=private</ERROR>"

    monkeypatch.setattr(cli, "MetadataClient", lambda **kw: client_for(handler))
    monkeypatch.chdir(tmp_path)
    args = [command, "reads:SRP1@submitted"]
    if command == "add":
        assert cli.main(["init"]) == 0
    assert cli.main(args) == 1
    error = capsys.readouterr().err
    assert reason in error
    assert "signature=private" not in error
    assert efetch_runs == requested_runs


def test_gse_resolves_only_explicitly_linked_samples_and_retrieves_missing_gsm():
    soft = {
        ("GSE1", "self"): "!Series_sample_id = GSM1\n!Series_sample_id = GSM2\n!Series_relation = SuperSeries of: GSE9",
        ("GSE1", "gsm"): "^SAMPLE = GSM1\n!Sample_relation = SRA: SRX1\n^SAMPLE = GSM9\n!Sample_relation = SRA: SRX9",
        ("GSM2", "self"): "^SAMPLE = GSM2\n!Sample_relation = SRA: SRR2",
    }
    accessions = []

    def handler(request):
        params = request.url.params
        if request.url.path.endswith("acc.cgi"):
            return soft[params["acc"], params["targ"]]
        accession = params["accession"]
        accessions.append(accession)
        if accession == "SRX1":
            return [pair()]
        assert accession == "SRR2"
        return [pair("SRR2", "SRX2")]

    files, _, _ = reads.search_reads(client_for(handler), "GSE1")
    assert set(accessions) == {"SRX1", "SRR2"}
    assert {(file["run"], file["geo_sample"]) for file in files} == {("SRR1", "GSM1"), ("SRR2", "GSM2")}
