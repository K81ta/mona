import httpx
import pytest

from mona.models import DataError, SpecError
from mona.planner import expand
from mona.providers import ProviderClient, checksums, ensembl, gencode, search_reference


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


def resolve(client, spec):
    return expand("reference", spec, resolve=ProviderClient(client).resolve, name="genome")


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


def test_numeric_release_union_preserves_exact_paths_and_versioned_identity(legacy):
    spec = {"provider": "ensembl", "release": "116", "species": "felis_catus",
            "files": ["Felis_catus.F.catus.dna.chromosome.*.fa.gz", "*chromosome.B.fa.gz"]}
    files = resolve(legacy, spec)
    assert [f["out"] for f in files] == [
        "data/genome/fasta/felis_catus/dna/Felis_catus.F.catus.dna.chromosome.A.fa.gz",
        "data/genome/fasta/felis_catus/dna/Felis_catus.F.catus.dna.chromosome.B.fa.gz"]
    for file in files:
        member = file["out"].removeprefix("data/genome/")
        assert file["source"] == {
            "kind": "reference", "provider": "ensembl", "distribution": "numbered:116:felis_catus:F.catus",
            "member": member, "assembly": "F.catus", "release": "116", "annotation": "116",
            "taxon": 9685, "species": "felis_catus", "url": f"{ensembl.FTP}/release-116/{member}",
        }


def test_each_glob_must_match(legacy):
    with pytest.raises(SpecError, match="'absent'"):
        resolve(legacy, {"provider": "ensembl", "release": "116", "taxon": 9685,
                         "files": ["*B.fa.gz", "absent"]})


@pytest.mark.parametrize("selection", [{}, {"files": ["*.fa.gz"]}])
def test_multiple_members_without_out(legacy, selection):
    result = resolve(legacy, {"provider": "ensembl", "release": "116", "taxon": 9685, **selection})
    assert len(result) == 3


def test_independent_distributions_with_identical_file_pattern(legacy):
    species = dict(legacy.documents[ensembl.REST + "/info/species"]["species"][0])
    species["name"] = "second_cat"
    legacy.documents[ensembl.REST + "/info/species"]["species"].append(species)
    url = ensembl.FTP + "/release-116/fasta/second_cat/dna/CHECKSUMS"
    legacy.documents[url] = "12345 2 second_cat.chromosome.A.fa.gz"
    with pytest.raises(SpecError, match=r"(?s)2 distributions.*felis_catus.*second_cat"):
        resolve(legacy, {"provider": "ensembl", "release": "116", "files": ["*A.fa.gz"]})


def test_historical_genome_absent_from_current_rest(legacy):
    base = ensembl.FTP + "/release-96"
    legacy.documents[base + "/species_EnsemblVertebrates.txt"] = (
        "#name\tspecies\ttaxonomy_id\tassembly\tassembly_accession\n"
        "Cat\tfelis_catus\t9685\tOldCat\tGCA_123456789.1\n")
    legacy.documents[base + "/gtf/felis_catus/CHECKSUMS"] = "00042 2 Felis_catus.OldCat.96.gtf.gz"
    spec = {"provider": "ensembl", "release": "96", "format": "gtf", "species": "Cat"}
    assert resolve(legacy, spec)[0]["source"]["assembly"] == "OldCat"


def test_calendar_release_resolves_catalogued_build_without_probing_file_metadata():
    root = "GCA/123/456/789/1/ensembl"
    older = root + "/2025_06/geneset/genes.gtf.bgz"
    future = root + "/2026_10/geneset/genes.gtf.bgz"
    builds = {date: {"paths": {"genebuild": {"files": {"annotations": {"genes.gtf.bgz": path}}}}}
              for date, path in [("2025_06", older), ("2026_10", future)]}
    assembly = {"name": "Cat1", "genebuild_providers": {"ensembl": builds}}
    index = {"species": {"Felis_catus": {"scientific_name": "Felis catus", "taxid": 9685,
                                         "assemblies": {"GCA_123456789.1": assembly}}}}
    url = ensembl.ORGANISMS + "/" + older
    inventory = url.rsplit("/", 1)[0] + "/md5sum.txt"
    client = Catalogue({
        "https://www.ensembl.org/api/metadata/releases": [{"name": "2026-07", "type": "integrated"}],
        "https://www.ensembl.org/api/search/genomes/v3": {"matches": [], "meta": {"total_hits": 0}},
        ensembl.INTEGRATED + "/2026-07.csv": (
            "# Changelog for release 2026-07\n"
            "assembly_accession,assembly_name,annotation_provider,geneset_updated,status\n"
            "GCA_123456789.1,Cat1,ensembl,2026-07-13,New\n"),
        ensembl.ORGANISMS + "/species.json": index,
        inventory: "a" * 32 + "  genes.gtf.bgz",
    })
    spec = {"provider": "ensembl", "assembly": "GCA_123456789.1", "format": "gtf",
            "files": ["geneset/*.gtf.bgz"]}
    rows = search_reference(client, spec, query="cat")
    assert [row["url"] for row in rows] == [url]
    entry, = resolve(client, spec)
    assert entry["source"]["release"] == "2026-07"
    assert entry["source"]["distribution"] == "integrated:2026-07:GCA_123456789.1:ensembl:2025_06"
    assert entry["out"] == "data/genome/geneset/genes.gtf.bgz"
    assert ProviderClient(None).locate_source(entry["source"]) == url
    assert inventory not in client.requests
    source = {key: entry["source"][key] for key in ("kind", "provider", "distribution", "release", "member")}
    assert ProviderClient(client).locate_source(source) == url
    assert inventory in client.requests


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
            "taxon": 9606, "assembly": "GRCh38", "files": ["*.basic.annotation.*"], "format": "gtf"}
    assert not search_reference(client, spec, query="mouse")
    entry, = resolve(client, spec)
    source = entry["source"]
    assert source["assembly"] == "GRCh38.p13"
    assert source["distribution"] == "gencode:human:47"
    assert source["member"] == "gencode.v47.basic.annotation.gtf.gz"
    assert source["url"] == root + "/" + source["member"]
    assert "checksum" not in source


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
    assert search_reference(Catalogue({}), {"files": ["*.gtf"]}, query="cat") == []
    assert sorted(visited) == [(p, "cat") for p in ("ensembl", "gencode", "ncbi_genbank", "ncbi_refseq")]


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
    entry, = resolve(client, {"provider": "ensembl", "assembly": "Cat1", "release": "2026-07",
                              "files": ["geneset/*.gtf.bgz"]})
    assert entry["source"]["url"] == root + "/geneset/genes.gtf.bgz"


def test_numbered_member_lookup_uses_only_its_inventory_and_exact_filename(legacy, monkeypatch):
    spec = {"provider": "ensembl", "release": "116", "taxon": 9685,
            "files": ["*chromosome.B.fa.gz"]}
    entry, = resolve(legacy, spec)
    source = entry["source"]
    inventory = source.pop("url").rsplit("/", 1)[0] + "/CHECKSUMS"
    source = {key: source[key] for key in ("kind", "provider", "distribution", "release", "member")}
    new_root = "https://mirror.example.org/moved"

    def moved(url, params=None):
        assert url == inventory
        return httpx.Response(200, text=legacy.documents[url],
                              request=httpx.Request("GET", new_root + "/CHECKSUMS"))

    monkeypatch.setattr(legacy, "get", moved)
    assert ProviderClient(legacy).locate_source(source) == new_root + "/" + source["member"].split("/")[-1]
    with pytest.raises(DataError, match="has no public location"):
        ProviderClient(legacy).locate_source(source | {"member": "fasta/felis_catus/dna/absent.fa.gz"})
