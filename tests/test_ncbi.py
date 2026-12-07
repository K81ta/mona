import hashlib
from contextlib import nullcontext
from csv import DictReader

import httpx
import pytest

from mona import cli
from mona.models import DataError, read_lock, read_manifest
from mona.planner import expand
from mona.providers import LocatedSource, ProviderClient, ncbi

REF = "GCF_002263795.3"
OLD = "GCF_002263795.1"
GEN = "GCA_002263795.4"
ANN = REF + "-RS_2024_12"
SUM = "aaba96d9fc65e5ebd1d652c6cee8794d"


def report(acc, name="ARS-UCD2.0"):
    return {"accession": acc, "organism": {"tax_id": 9913, "organism_name": "Bos taurus"},
            "assembly_info": {"assembly_name": name, "release_date": "2023-07-01"},
            "annotation_info": {"name": ANN}}


def index(*links):
    return "".join(f'<a href="{link}">{link}</a>' for link in links)


class Client:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def get(self, url, params=None):
        self.calls.append((url, params))
        body = self.routes[url]
        if callable(body):
            body = body(params)
        req = httpx.Request("GET", url)
        if isinstance(body, int):
            return httpx.Response(body, request=req).raise_for_status()
        if isinstance(body, dict):
            return httpx.Response(200, json=body, request=req)
        return httpx.Response(200, text=body, request=req)


def api(resource, value):
    return f"{ncbi.API}/{resource}/{value}/dataset_report"


def catalog(url, *paths):
    return {
        url: index("/genomes/", "https://www.hhs.gov/", "md5checksums.txt",
                   *(p for p in paths if "/" not in p)),
        url + "md5checksums.txt": "".join(f"{SUM}  ./{p}\n" for p in paths),
    }


def test_pin_real_flat_release_even_if_current_release_changes():
    url = f"{ncbi.FTP}/annotation_releases/9913/{ANN}/"
    filename = REF + "_ARS-UCD2.0_genomic.gtf.gz"
    item = report(REF)
    item["annotation_info"]["name"] = REF + "-RS_2026_11"
    client = Client({api("accession", REF): {"reports": [item]},
                     **catalog(url, filename, "Assembly/chr1.fna.gz")})
    spec = {"provider": "ncbi_refseq", "assembly": REF, "annotation": ANN, "format": "gtf"}
    assert ncbi.search(client, spec) == [{
        "unit": f"annotation:{REF}:{ANN}", "provider": "ncbi_refseq", "species": "Bos taurus", "taxon": 9913,
        "assembly": REF, "release": "2023-07-01", "annotation": ANN, "format": "gtf",
        "relative_path": filename, "filename": filename, "url": url + filename,
        "checksum": "md5:" + SUM,
    }]
    assert client.calls[0][1]["filters.assembly_version"] == "all_assemblies"


def test_legacy_numeric_release_selects_assembly_subdirectory():
    parent = f"{ncbi.FTP}/annotation_releases/9913/106/"
    assembly_dir = OLD + "_ARS-UCD1.2/"
    item = report(OLD, "ARS-UCD1.2")
    client = Client({
        api("assembly_name", "ARS-UCD1.2"): {"reports": [item]},
        parent: index(assembly_dir, REF + "_OTHER/", "report.xml"),
        **catalog(parent + assembly_dir, "dir/sub/chr1.fna.gz"),
    })
    spec = {"provider": "ncbi_refseq", "assembly": "ARS-UCD1.2",
            "species": "bos_taurus", "annotation": "106", "format": "fasta"}
    row, = ncbi.search(client, spec)
    assert row["relative_path"] == "dir/sub/chr1.fna.gz"
    assert row["filename"] == "chr1.fna.gz"
    assert row["url"] == parent + assembly_dir + row["relative_path"]
    assert row["annotation"] == "106"


def test_genbank_filter_and_paginated_reports():
    parent = f"{ncbi.FTP}/GCA/002/263/795/"
    directory = GEN + "_ARS-UCD2.0/"
    filename = GEN + "_ARS-UCD2.0_genomic.fna.gz"

    def pages(params):
        assert params["filters.assembly_source"] == "genbank"
        if params.get("page_token") == "next":
            return {"reports": [report(GEN)]}
        return {"reports": [report(REF)], "next_page_token": "next"}

    client = Client({api("taxon", "9913"): pages, parent: index(directory, "Parent/"),
                     **catalog(parent + directory, filename)})
    spec = {"provider": "ncbi_genbank", "taxon": 9913, "release": "2023-07-01", "format": "fna"}
    row, = ncbi.search(client, spec, "ARS-UCD2.0")
    assert row["assembly"] == GEN
    assert row["url"] == parent + directory + filename
    assert ncbi.search(client, spec, "unrelated") == []


@pytest.mark.parametrize("filters", [{"taxon": 9606}, {"species": "Homo sapiens"},
                                     {"release": "2020-01-01"},
                                     {"annotation": "GCF_000001405.40-RS_2024_12"}])
def test_constraints_are_conjunctive(filters):
    client = Client({api("accession", REF): {"reports": [report(REF)]}})
    assert ncbi.search(client, {"provider": "ncbi_refseq", "assembly": REF, **filters}) == []


def test_wrong_source_and_absent_archive_do_not_fall_back():
    assert ncbi.search(Client({}), {"provider": "ncbi_genbank", "assembly": REF}) == []
    url = f"{ncbi.FTP}/annotation_releases/9913/{ANN}/"
    item = report(REF)
    item["annotation_info"]["name"] = REF + "-RS_2026_11"
    client = Client({api("accession", REF): {"reports": [item]}, url: 404})
    assert ncbi.search(client, {"provider": "ncbi_refseq", "annotation": ANN}) == []


def test_query_unknown_taxon_falls_back_to_dataset_search_text():
    def free_text(params):
        assert params["filters.search_text"] == "Broad Institute"
        return {}

    client = Client({api("taxon", "Broad%20Institute"): {}, api("taxon", "1"): free_text})
    assert ncbi.search(client, {"provider": "ncbi_genbank"}, "Broad Institute") == []


def test_repeated_page_token_and_invalid_checksums_raise():
    client = Client({api("taxon", "9913"): {"next_page_token": "again"}})
    with pytest.raises(DataError, match="repeated"):
        ncbi.search(client, {"provider": "ncbi_refseq", "taxon": 9913})
    client = Client({"http://test/": index("md5checksums.txt"),
                     "http://test/md5checksums.txt": SUM + "  ./../elsewhere"})
    with pytest.raises(DataError, match="Unsafe path"):
        list(ncbi._files(client, "http://test/"))


def test_genbank_distribution_declares_versioned_assembly_without_annotation():
    parent = f"{ncbi.FTP}/GCA/002/263/795/"
    directory = f"{GEN}_ARS-UCD2.0/"
    filename = f"{GEN}_ARS-UCD2.0_genomic.fna.gz"
    digest = "187dfe6ffaa6be5d5de35b9f3ce0826b"
    item = report(GEN)
    del item["annotation_info"]
    url = parent + directory
    routes = {api("accession", GEN): {"reports": [item]}, parent: index(directory),
              url: index(filename, "md5checksums.txt"),
              url + "md5checksums.txt": f"{digest}  ./{filename}\n"}

    provider = ProviderClient(Client(routes))
    spec = {"provider": "ncbi_genbank", "assembly": GEN, "files": [filename]}
    entry, = expand("reference", spec, resolve=provider.resolve, out_dir="data/cow")
    assert entry == {"out": "data/cow/" + filename,
                     "source": {"kind": "reference", "provider": "ncbi_genbank",
                                "member": filename, "assembly": GEN}}


def test_implicit_refseq_annotation_selects_official_archived_distribution():
    parent = f"{ncbi.FTP}/GCF/002/263/795/"
    assembly = f"{REF}_ARS-UCD2.0/"
    member = f"{REF}_ARS-UCD2.0_genomic.gff.gz"
    archive = f"{ncbi.FTP}/annotation_releases/9913/{ANN}/"
    routes = {api("accession", REF): {"reports": [report(REF)]}, parent: index(assembly),
              **catalog(parent + assembly, member), **catalog(archive, member)}

    provider = ProviderClient(Client(routes))
    spec = {"provider": "ncbi_refseq", "assembly": REF, "files": [member]}
    entry, = expand("reference", spec, resolve=provider.resolve)
    source = entry["source"]
    assert entry["out"] == "data/ncbi_refseq/" + member
    assert source == {"kind": "reference", "provider": "ncbi_refseq", "assembly": REF,
                      "annotation": ANN, "member": member}
    assert provider.locate_source(source) == LocatedSource(archive + member, checksum=f"md5:{SUM}")


def test_unarchived_refseq_annotation_rechecks_frozen_release_before_using_mutable_path():
    parent = f"{ncbi.FTP}/GCF/002/263/795/"
    assembly = f"{REF}_ARS-UCD2.0/"
    member = f"{REF}_ARS-UCD2.0_genomic.gff.gz"
    archive = f"{ncbi.FTP}/annotation_releases/9913/{ANN}/"
    reports = {"reports": [report(REF)]}
    routes = {api("accession", REF): reports, parent: index(assembly),
              **catalog(parent + assembly, member), archive: 404}
    provider = ProviderClient(Client(routes))
    spec = {"provider": "ncbi_refseq", "assembly": REF, "files": [member]}
    entry, = expand("reference", spec, resolve=provider.resolve)
    source = entry["source"]
    assert source["annotation"] == ANN
    assert provider.locate_source(source) == LocatedSource(parent + assembly + member, checksum=f"md5:{SUM}")
    reports["reports"][0]["annotation_info"]["name"] = REF + "-RS_2026_11"
    with pytest.raises(DataError, match="has no public location"):
        provider.locate_source(source)


def test_genbank_renewal_uses_exact_versioned_member_under_moved_ftp_directory():
    parent = f"{ncbi.FTP}/GCA/002/263/795/"
    moved = f"{GEN}_RENAMED/"
    member = "segments/chr1.fna.gz"
    routes = {parent: index(moved, f"{GEN[:-1]}5_OTHER/"), **catalog(parent + moved, member)}
    provider = ProviderClient(Client(routes))
    source = {"kind": "reference", "provider": "ncbi_genbank", "assembly": GEN, "member": member}
    assert provider.locate_source(source) == LocatedSource(parent + moved + member, checksum=f"md5:{SUM}")
    with pytest.raises(DataError, match="has no public location"):
        provider.locate_source(source | {"member": "elsewhere/chr1.fna.gz"})


@pytest.mark.parametrize("mode", [[], ["--update"]])
def test_genbank_sync_verifies_published_sha256(tmp_path, monkeypatch, capsys, mode):
    from mona import fetcher, operations

    parent = f"{ncbi.FTP}/GCA/002/263/795/"
    directory = f"{GEN}_ARS-UCD2.0/"
    url = parent + directory
    member = "segments/chr1.fna.gz"
    inventory = "sha256checksums.txt"
    expected = b"right"
    delivered = b"wrong"
    digest = hashlib.sha256(expected).hexdigest()
    item = report(GEN)
    del item["annotation_info"]
    client = Client({
        api("accession", GEN): {"reports": [item]},
        parent: index(directory),
        url: index("segments/", inventory),
        url + inventory: f"{digest.upper()} *./{member}\n",
    })
    transfers = []

    def download(request):
        assert str(request.url) == url + member
        transfers.append(str(request.url))
        return httpx.Response(200, stream=httpx.ByteStream(delivered),
                              headers={"Content-Length": str(len(delivered))})

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "MetadataClient", lambda **kwargs: nullcontext(client))
    monkeypatch.setattr(operations, "MetadataClient", lambda **kwargs: nullcontext(client))
    monkeypatch.setattr(fetcher, "_http_client", lambda *args, **kwargs: httpx.Client(
        transport=httpx.MockTransport(download),
    ))
    out = "chr1.fna.gz"
    assert cli.main(["add", f"genbank:{GEN}", "--file", member, "--out", out]) == 0
    source = read_manifest(tmp_path / "mona.toml")[out]
    assert source == {"kind": "reference", "provider": "ncbi_genbank", "assembly": GEN, "member": member}
    assert ProviderClient(client).locate_source(source) == LocatedSource(url + member, checksum=f"sha256:{digest}")
    assert not transfers

    assert cli.main(["sync", *mode]) == 1
    assert "Transfer checksum mismatch: expected sha256:" in capsys.readouterr().err
    assert not (tmp_path / out).exists()
    assert not (tmp_path / "mona.lock").exists()
    assert not list(tmp_path.rglob(".mona-stage-*"))

    delivered = expected
    assert cli.main(["sync", *mode]) == 0
    assert (tmp_path / out).read_bytes() == expected
    assert read_lock(tmp_path / "mona.lock") == {out: {"size_bytes": len(expected), "sha256": digest}}
    assert transfers == [url + member] * 2


def test_renewal_rejects_same_exact_member_in_multiple_assembly_directories():
    parent = f"{ncbi.FTP}/GCA/002/263/795/"
    first, second = f"{GEN}_FIRST/", f"{GEN}_SECOND/"
    member = "segments/chr1.fna.gz"
    client = Client({parent: index(first, second), **catalog(parent + first, member),
                     **catalog(parent + second, member)})
    source = {"kind": "reference", "provider": "ncbi_genbank", "assembly": GEN, "member": member}
    with pytest.raises(DataError, match="Ambiguous NCBI member segments/chr1.fna.gz"):
        ProviderClient(client).locate_source(source)


@pytest.mark.parametrize("body", ["broken", "[]", {"reports": 1}, {"reports": [{}]},
                                  {"next_page_token": []}])
def test_invalid_datasets_response_is_runtime_error(body):
    client = Client({api("accession", REF): body})
    with pytest.raises(DataError, match="NCBI"):
        ncbi.search(client, {"provider": "ncbi_refseq", "assembly": REF})


def test_refseq_search_round_trip_with_annotation_archive_404(tmp_path, monkeypatch, capsys):
    parent = f"{ncbi.FTP}/GCF/002/263/795/"
    directory = f"{REF}_ARS-UCD2.0/"
    fasta = f"{REF}_ARS-UCD2.0_genomic.fna.gz"
    gff = f"{REF}_ARS-UCD2.0_genomic.gff.gz"
    archive = f"{ncbi.FTP}/annotation_releases/9913/{ANN}/"
    item = report(REF)
    client = Client({api("accession", REF): {"reports": [item]}, parent: index(directory),
                     **catalog(parent + directory, fasta, gff), archive: 404})
    monkeypatch.setattr(cli, "MetadataClient", lambda **kwargs: nullcontext(client))
    monkeypatch.chdir(tmp_path)
    unqualified = f"refseq:{REF}"
    qualified = f"{unqualified}@{ANN}"
    fasta_source = {"kind": "reference", "provider": "ncbi_refseq", "assembly": REF, "member": fasta}
    gff_source = fasta_source | {"member": gff, "annotation": ANN}

    assert cli.main(["search", qualified, "--file", gff]) == 0
    result = capsys.readouterr()
    assert result.err == ""
    row, = DictReader(result.out.splitlines(), delimiter="\t")
    assert (row["source"], row["file"]) == (qualified, gff)
    assert archive in [url for url, _ in client.calls]
    assert parent + directory in [url for url, _ in client.calls]

    assert cli.main(["search", unqualified, "--file", fasta, "--file", gff]) == 0
    rows = list(DictReader(capsys.readouterr().out.splitlines(), delimiter="\t"))
    assert {(row["source"], row["file"]) for row in rows} == {(unqualified, fasta), (qualified, gff)}
    assert cli.main(["add", unqualified, "--file", fasta, "--file", gff, "--out-dir", "data"]) == 0
    assert cli.main(["add", "replace.gz"]) == 0
    manifest = tmp_path / "mona.toml"
    expected = {f"data/{fasta}": fasta_source, f"data/{gff}": gff_source}
    for row in rows:
        member = row["file"]
        selection = [row["source"], "--file", member]
        assert cli.main(["add", *selection, "--out", f"roundtrip/{member}"]) == 0
        assert cli.main(["replace", "replace.gz", *selection]) == 0
        source = expected[f"data/{member}"]
        expected.update({f"roundtrip/{member}": source, "replace.gz": source})
        assert read_manifest(manifest) == expected

    original = manifest.read_bytes()
    assert cli.main(["add", unqualified, "--file", fasta, "--file", gff, "--out-dir", "data"]) == 2
    assert manifest.read_bytes() == original
    item["annotation_info"]["name"] = REF + "-RS_2026_11"
    assert cli.main(["add", qualified, "--file", gff, "--out", "must-not-exist.gz"]) == 2
    assert manifest.read_bytes() == original


def test_search_round_trip_for_genbank(tmp_path, monkeypatch, capsys):
    parent = f"{ncbi.FTP}/GCA/002/263/795/"
    directory = f"{GEN}_ARS-UCD2.0/"
    member = f"{GEN}_ARS-UCD2.0_genomic.fna.gz"
    item = report(GEN)
    del item["annotation_info"]
    client = Client({api("accession", GEN): {"reports": [item]}, parent: index(directory),
                     **catalog(parent + directory, member)})
    monkeypatch.setattr(cli, "MetadataClient", lambda **kwargs: nullcontext(client))
    monkeypatch.chdir(tmp_path)
    target = f"genbank:{GEN}"
    assert cli.main(["search", target, "--file", member]) == 0
    result = capsys.readouterr()
    assert result.err == ""
    row, = DictReader(result.out.splitlines(), delimiter="\t")
    assert (row["source"], row["file"]) == (target, member)
    selection = [row["source"], "--file", row["file"]]
    assert cli.main(["add", *selection, "--out", "added.fna.gz"]) == 0
    assert cli.main(["add", "local.fna.gz"]) == 0
    assert cli.main(["replace", "local.fna.gz", *selection]) == 0
    source = {"kind": "reference", "provider": "ncbi_genbank", "assembly": GEN, "member": member}
    assert read_manifest(tmp_path / "mona.toml") == {"added.fna.gz": source, "local.fna.gz": source}


def test_refseq_add_rejects_ambiguous_destinations(tmp_path, monkeypatch):
    parent = f"{ncbi.FTP}/GCF/002/263/795/"
    first, second = f"{REF}_FIRST/", f"{REF}_SECOND/"
    shared, unique = "shared.fna.gz", "unique.fna.gz"
    client = Client({api("accession", REF): {"reports": [report(REF)]}, parent: index(first, second),
                     **catalog(parent + first, shared, unique), **catalog(parent + second, shared)})
    monkeypatch.setattr(cli, "MetadataClient", lambda **kwargs: nullcontext(client))
    monkeypatch.chdir(tmp_path)
    target = f"refseq:{REF}"
    manifest = tmp_path / "mona.toml"
    for selectors in ([], ["--file", shared], ["--glob", "*.fna.gz"]):
        assert cli.main(["add", target, *selectors]) == 2
        assert not manifest.exists()
    assert cli.main(["add", target, "--file", unique]) == 0
    assert read_manifest(manifest) == {f"data/ncbi_refseq/{unique}": {
        "kind": "reference", "provider": "ncbi_refseq", "assembly": REF, "member": unique,
    }}
