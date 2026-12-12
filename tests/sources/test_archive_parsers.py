"""Regression fixtures for archive parsing independent of the CLI wire format."""

import httpx
import pytest

from mona.core.errors import DataError
from mona.sources.archives import LocatedSource, checksums, ensembl, ncbi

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

    rows = ncbi.search(Client(routes), {"provider": "ncbi_genbank", "assembly": GEN, "format": "fasta"})
    row, = rows
    assert row["relative_path"] == filename
    assert row["unit"] == f"assembly:{GEN}"
    assert row["checksum"] == "md5:" + digest


def test_implicit_refseq_annotation_selects_official_archived_distribution():
    parent = f"{ncbi.FTP}/GCF/002/263/795/"
    assembly = f"{REF}_ARS-UCD2.0/"
    member = f"{REF}_ARS-UCD2.0_genomic.gff.gz"
    archive = f"{ncbi.FTP}/annotation_releases/9913/{ANN}/"
    routes = {api("accession", REF): {"reports": [report(REF)]}, parent: index(assembly),
              **catalog(parent + assembly, member), **catalog(archive, member)}

    client = Client(routes)
    row, = ncbi.search(client, {"provider": "ncbi_refseq", "assembly": REF, "format": "gff3"})
    assert row["unit"] == f"annotation:{REF}:{ANN}"
    assert row["relative_path"] == member
    identity = {"provider": "ncbi_refseq", "assembly": REF, "annotation": ANN}
    assert ncbi.locate(client, identity, member) == LocatedSource(archive + member, checksum=f"md5:{SUM}")


def test_unarchived_refseq_annotation_rechecks_frozen_release_before_using_mutable_path():
    parent = f"{ncbi.FTP}/GCF/002/263/795/"
    assembly = f"{REF}_ARS-UCD2.0/"
    member = f"{REF}_ARS-UCD2.0_genomic.gff.gz"
    archive = f"{ncbi.FTP}/annotation_releases/9913/{ANN}/"
    reports = {"reports": [report(REF)]}
    routes = {api("accession", REF): reports, parent: index(assembly),
              **catalog(parent + assembly, member), archive: 404}
    client = Client(routes)
    identity = {"provider": "ncbi_refseq", "assembly": REF, "annotation": ANN}
    assert ncbi.locate(client, identity, member) == LocatedSource(parent + assembly + member, checksum=f"md5:{SUM}")
    reports["reports"][0]["annotation_info"]["name"] = REF + "-RS_2026_11"
    assert ncbi.locate(client, identity, member) is None


def test_genbank_renewal_uses_exact_versioned_member_under_moved_ftp_directory():
    parent = f"{ncbi.FTP}/GCA/002/263/795/"
    moved = f"{GEN}_RENAMED/"
    member = "segments/chr1.fna.gz"
    routes = {parent: index(moved, f"{GEN[:-1]}5_OTHER/"), **catalog(parent + moved, member)}
    client = Client(routes)
    identity = {"provider": "ncbi_genbank", "assembly": GEN}
    assert ncbi.locate(client, identity, member) == LocatedSource(parent + moved + member, checksum=f"md5:{SUM}")
    assert ncbi.locate(client, identity, "elsewhere/chr1.fna.gz") is None


def test_renewal_rejects_same_exact_member_in_multiple_assembly_directories():
    parent = f"{ncbi.FTP}/GCA/002/263/795/"
    first, second = f"{GEN}_FIRST/", f"{GEN}_SECOND/"
    member = "segments/chr1.fna.gz"
    client = Client({parent: index(first, second), **catalog(parent + first, member),
                     **catalog(parent + second, member)})
    identity = {"provider": "ncbi_genbank", "assembly": GEN}
    with pytest.raises(DataError, match="Ambiguous NCBI member segments/chr1.fna.gz"):
        ncbi.locate(client, identity, member)


@pytest.mark.parametrize("body", ["broken", "[]", {"reports": 1}, {"reports": [{}]},
                                  {"next_page_token": []}])
def test_invalid_datasets_response_is_runtime_error(body):
    client = Client({api("accession", REF): body})
    with pytest.raises(DataError, match="NCBI"):
        ncbi.search(client, {"provider": "ncbi_refseq", "assembly": REF})


class Catalogue:
    def __init__(self, documents):
        self.documents = documents
        self.requests = []

    def get(self, url, params=None):
        self.requests.append(url)
        data = self.documents.get(url)
        kwargs = {"json": data} if isinstance(data, (list, dict)) else {"text": data or ""}
        return httpx.Response(404 if data is None else 200, request=httpx.Request("GET", url),
                              **kwargs).raise_for_status()

    def head(self, url):
        pytest.fail(f"unexpected HEAD for {url}")


def species_catalogue(release):
    return f"{ensembl.FTP}/release-{release}/species_EnsemblVertebrates.txt"


def test_malformed_and_unsafe_catalogues_are_runtime_errors():
    with pytest.raises(DataError):
        checksums("incorrect name.gtf", "md5sum.txt")
    with pytest.raises(DataError):
        checksums("a" * 32 + "  ../remote.gtf", "md5sum.txt")
    with pytest.raises(DataError):
        ensembl.search(Catalogue({species_catalogue(112): "malformed"}),
                       {"release": "112"})


def test_malformed_inventory_diagnostic_omits_sensitive_urls():
    with pytest.raises(DataError, match="Invalid MD5 in MD5SUMS at line 2") as error:
        checksums("# description\nhttps://host/data?token=payload-secret", "https://host/MD5SUMS?token=inventory-secret")
    assert "secret" not in str(error.value)
