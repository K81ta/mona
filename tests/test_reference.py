import httpx
import pytest

from mona.models import DataError, SpecError, validate_lock
from mona.providers import checksums, ensembl, gencode, resolve_reference, search_reference


class Catalogue:
    def __init__(self, documents):
        self.documents = documents
        self.heads = []

    def get(self, url, params=None):
        data = self.documents.get(url)
        kwargs = {"json": data} if isinstance(data, (list, dict)) else {"text": data or ""}
        return httpx.Response(404 if data is None else 200, request=httpx.Request("GET", url),
                              **kwargs).raise_for_status()

    def head(self, url):
        self.heads.append(url)
        return httpx.Response(200, headers={"Content-Length": "1234"})


def resolve(client, spec):
    package = resolve_reference(client, "genome", spec)
    validate_lock({"lock_version": 1, "directory": "data", "packages": [package]})
    return package


@pytest.fixture
def legacy():
    species = {"name": "felis_catus", "display_name": "Cat", "release": 116,
               "taxon_id": "9685", "assembly": "F.catus", "accession": "GCA_123456789.1"}
    directory = ensembl.FTP + "/release-116/fasta/felis_catus/dna"
    document = ("12345 2 Felis_catus.F.catus.dna.chromosome.A.fa.gz\n"
                "12346 3 Felis_catus.F.catus.dna.chromosome.B.fa.gz\n"
                "12344 4 Felis_catus.F.catus.dna.toplevel.fa.gz\n")
    return Catalogue({ensembl.REST + "/info/species": {"species": [species]},
                      directory + "/CHECKSUMS": document})


def test_numeric_release_union_preserves_exact_paths_and_digest(legacy):
    spec = {"provider": "ensembl", "release": "116", "species": "felis_catus",
            "files": ["Felis_catus.F.catus.dna.chromosome.*.fa.gz", "*chromosome.B.fa.gz"],
            "extract": True}
    package = resolve(legacy, spec)
    files = package["files"]
    assert [f["path"] for f in files] == [
        "genome/Felis_catus.F.catus.dna.chromosome.A.fa",
        "genome/Felis_catus.F.catus.dna.chromosome.B.fa"]
    assert [f["checksum"] for f in files] == ["bsd:12345:2", "bsd:12346:3"]
    assert all(f["size_bytes"] == 1234 and f["extract"] for f in files)
    assert len(legacy.heads) == 2


@pytest.mark.parametrize("selection", [{}, {"file": "*.fa.gz"}, {"files": ["*B.fa.gz", "absent"]}])
def test_rejects_ambiguous_or_missing_selection(legacy, selection):
    with pytest.raises(SpecError):
        resolve(legacy, {"provider": "ensembl", "release": "116", "taxon": 9685, **selection})
    assert legacy.heads == []


def test_independent_distributions_with_identical_file_pattern(legacy):
    species = dict(legacy.documents[ensembl.REST + "/info/species"]["species"][0])
    species["name"] = "second_cat"
    legacy.documents[ensembl.REST + "/info/species"]["species"].append(species)
    url = ensembl.FTP + "/release-116/fasta/second_cat/dna/CHECKSUMS"
    legacy.documents[url] = "12345 2 second_cat.chromosome.A.fa.gz"
    with pytest.raises(SpecError, match="2 distributions"):
        resolve(legacy, {"provider": "ensembl", "release": "116", "files": ["*A.fa.gz"]})


def test_historical_genome_absent_from_current_rest(legacy):
    base = ensembl.FTP + "/release-96"
    legacy.documents[base + "/species_EnsemblVertebrates.txt"] = (
        "#name\tspecies\ttaxonomy_id\tassembly\tassembly_accession\n"
        "Cat\tfelis_catus\t9685\tOldCat\tGCA_123456789.1\n")
    legacy.documents[base + "/gtf/felis_catus/CHECKSUMS"] = "00042 2 Felis_catus.OldCat.96.gtf.gz"
    spec = {"provider": "ensembl", "release": "96", "format": "gtf", "species": "Cat"}
    assert resolve(legacy, spec)["assembly"] == "OldCat"


def test_calendar_release_resolves_catalogued_build_and_lazy_md5():
    root = "GCA/123/456/789/1/ensembl"
    older = root + "/2025_06/geneset/genes.gtf.bgz"
    future = root + "/2026_10/geneset/genes.gtf.bgz"
    builds = {date: {"paths": {"genebuild": {"files": {"annotations": {"genes.gtf.bgz": path}}}}}
              for date, path in [("2025_06", older), ("2026_10", future)]}
    assembly = {"name": "Cat1", "genebuild_providers": {"ensembl": builds}}
    index = {"species": {"Felis_catus": {"scientific_name": "Felis catus", "taxid": 9685,
                                         "assemblies": {"GCA_123456789.1": assembly}}}}
    md5 = "a" * 32
    url = ensembl.ORGANISMS + "/" + older
    client = Catalogue({
        "https://www.ensembl.org/api/metadata/releases": [{"name": "2026-07", "type": "integrated"}],
        "https://www.ensembl.org/api/search/genomes/v3": {"matches": [], "meta": {"total_hits": 0}},
        ensembl.INTEGRATED + "/2026-07.csv": (
            "# Changelog for release 2026-07\n"
            "assembly_accession,assembly_name,annotation_provider,geneset_updated,status\n"
            "GCA_123456789.1,Cat1,ensembl,2026-07-13,New\n"),
        ensembl.ORGANISMS + "/species.json": index,
        url.rsplit("/", 1)[0] + "/md5sum.txt": md5 + "  genes.gtf.bgz",
    })
    spec = {"provider": "ensembl", "assembly": "GCA_123456789.1", "format": "gtf",
            "file": "geneset/*.gtf.bgz", "extract": True}
    rows = search_reference(client, spec, query="cat")
    assert [row["url"] for row in rows] == [url]
    assert not client.heads
    package = resolve(client, spec)
    assert package["release"] == "2026-07"
    assert package["files"][0]["checksum"] == "md5:" + md5
    assert package["files"][0]["path"] == "genome/geneset/genes.gtf"


def test_gencode_releases_and_filtered_files():
    html = """<table><tr><td>05.2025</td><td><a>50</a></td><td>N - current</td>
              <td>06.2026</td><td>GRCh38.p14</td></tr><tr><td></td><td>47</td>
              <td></td><td></td><td>GRCh38.p13</td></tr></table>"""
    checksum = "a" * 32
    root = gencode.FTP + "/Gencode_human/release_47"
    client = Catalogue({"https://www.gencodegenes.org/human/releases.html": html,
                        root + "/MD5SUMS": checksum + "  gencode.v47.basic.annotation.gtf.gz\n" +
                        "b" * 32 + "  gencode.v47.annotation.gtf.gz"})
    spec = {"provider": "gencode", "release": "47", "species": "Homo_sapiens",
            "taxon": 9606, "assembly": "GRCh38", "file": "*.basic.annotation.*", "format": "gtf"}
    assert not search_reference(client, spec, query="mouse")
    package = resolve(client, spec)
    assert package["assembly"] == "GRCh38.p13"
    assert package["files"][0]["checksum"] == "md5:" + checksum


def test_malformed_and_unsafe_catalogues_are_runtime_errors():
    with pytest.raises(DataError):
        checksums("incorrect name.gtf", "md5sum.txt")
    with pytest.raises(DataError):
        checksums("a" * 32 + "  ../remote.gtf", "md5sum.txt")
    with pytest.raises(DataError):
        ensembl.search(Catalogue({ensembl.REST + "/info/species": {"species": ["malformed"]}}),
                       {"release": "112"})


def test_search_without_provider_uses_all_reference_providers(monkeypatch):
    from mona.providers import ncbi

    visited = []
    def fake(client, spec, query=None):
        visited.append((spec["provider"], query))
        return []
    for provider in (ensembl, gencode, ncbi):
        monkeypatch.setattr(provider, "search", fake)
    assert search_reference(Catalogue({}), {"file": "*.gtf"}, query="cat") == []
    assert sorted(visited) == [(p, "cat") for p in ("ensembl", "gencode", "ncbi_genbank", "ncbi_refseq")]


def test_checksum_only_when_head_method_unavailable(legacy, monkeypatch):
    def head(url):
        return httpx.Response(405, request=httpx.Request("HEAD", url)).raise_for_status()

    monkeypatch.setattr(legacy, "head", head)
    file = resolve(legacy, {"provider": "ensembl", "release": "116",
                            "file": "*chromosome.B.fa.gz"})["files"][0]
    assert "size_bytes" not in file
    assert file["checksum"] == "bsd:12346:3"


def test_indexed_assembly_uses_published_release_root_without_global_catalogue():
    root = ensembl.ORGANISMS + "/GCA/123/456/789/1/ensembl/2026_03"
    hit = {"assembly": {"name": "Cat1", "accession_id": "GCA_123456789.1"},
           "release": {"name": "2026-07"}, "ftp_url": root.replace("https:", "http:") + "/",
           "scientific_name": "Felis catus", "taxonomy_id": "9685", "genome_id": "test-uuid"}
    client = Catalogue({
        "https://www.ensembl.org/api/search/genomes/v3": {"meta": {"total_hits": 1}, "matches": [hit]},
        "https://www.ensembl.org/api/metadata/genome/test-uuid/ftplinks": [
            {"dataset": "genebuild", "url": root + "/geneset"}],
        root + "/geneset/md5sum.txt": "a" * 32 + "  genes.gtf.bgz"})
    package = resolve(client, {"provider": "ensembl", "assembly": "Cat1", "release": "2026-07",
                               "file": "geneset/*.gtf.bgz"})
    assert package["files"][0]["url"] == root + "/geneset/genes.gtf.bgz"
