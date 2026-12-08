import hashlib
from contextlib import nullcontext
from csv import DictReader

import httpx
import pytest

from mona import cli
from mona.models import DataError, SpecError, read_manifest
from mona.planner import expand_source, parse_source
from mona.providers import (
    LocatedSource,
    ProviderClient,
    checksums,
    ensembl,
    gencode,
    search_reference,
)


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


def declarations(client, source, *globs):
    return expand_source(parse_source(source), client=ProviderClient(client), globs=globs,
                         out_dir="data/genome", diagnostic=pytest.fail)


def species_catalogue(release):
    return f"{ensembl.FTP}/release-{release}/species_EnsemblVertebrates.txt"


@pytest.fixture
def legacy():
    species = ("#name\tspecies\ttaxonomy_id\tassembly\tassembly_accession\n"
               "Cat\tfelis_catus\t9685\tF.catus.p4\tGCA_123456789.1\n")
    directory = ensembl.FTP + "/release-116/fasta/felis_catus/dna"
    document = ("12345 2 Felis_catus.F.catus.dna.chromosome.A.fa.gz\n"
                "12346 3 Felis_catus.F.catus.dna.chromosome.B.fa.gz\n"
                "12344 4 Felis_catus.F.catus.dna.toplevel.fa.gz\n")
    return Catalogue({species_catalogue(116): species,
                      directory + "/CHECKSUMS": document})


def test_numeric_release_union_preserves_exact_paths_and_versioned_identity(legacy):
    files = declarations(legacy, "ensembl:116/felis_catus/F.catus",
                         "Felis_catus.F.catus.dna.chromosome.*.fa.gz", "*chromosome.B.fa.gz")
    assert [f["out"] for f in files] == [
        "data/genome/fasta/felis_catus/dna/Felis_catus.F.catus.dna.chromosome.A.fa.gz",
        "data/genome/fasta/felis_catus/dna/Felis_catus.F.catus.dna.chromosome.B.fa.gz"]
    for file in files:
        member = file["out"].removeprefix("data/genome/")
        assert file["source"] == {
            "kind": "reference", "provider": "ensembl", "member": member,
            "assembly": "F.catus.p4", "release": "116", "species": "felis_catus",
        }


def test_each_glob_must_match(legacy):
    with pytest.raises(SpecError, match="'absent'"):
        declarations(legacy, "ensembl:116/felis_catus", "*B.fa.gz", "absent")


@pytest.mark.parametrize("globs", [(), ("*.fa.gz",)])
def test_multiple_members_without_out(legacy, globs):
    result = declarations(legacy, "ensembl:116/felis_catus", *globs)
    assert len(result) == 3


def test_independent_distributions_with_identical_file_pattern(legacy):
    legacy.documents[species_catalogue(116)] += "Other\tsecond_cat\t9686\tF.other\tGCA_123456788.1\n"
    url = ensembl.FTP + "/release-116/fasta/second_cat/dna/CHECKSUMS"
    legacy.documents[url] = "12345 2 second_cat.chromosome.A.fa.gz"
    inventory = ProviderClient(legacy).reference_inventory(
        {"provider": "ensembl", "release": "116", "files": ["*A.fa.gz"]}, diagnostic=pytest.fail,
    )
    assert [(row["species"], source["member"].rsplit("/", 1)[-1]) for row, source in inventory] == [
        ("felis_catus", "Felis_catus.F.catus.dna.chromosome.A.fa.gz"),
        ("second_cat", "second_cat.chromosome.A.fa.gz"),
    ]


def test_historical_genome_uses_its_release_specific_species_catalogue(legacy):
    base = ensembl.FTP + "/release-96"
    legacy.documents[species_catalogue(96)] = (
        "#name\tspecies\ttaxonomy_id\tassembly\tassembly_accession\n"
        "Cat\tfelis_catus\t9685\tOldCat\tGCA_123456789.1\n")
    legacy.documents[base + "/gtf/felis_catus/CHECKSUMS"] = "00042 2 Felis_catus.OldCat.96.gtf.gz"
    spec = {"provider": "ensembl", "release": "96", "format": "gtf", "species": "Cat"}
    (_, source), = ProviderClient(legacy).reference_inventory(spec, diagnostic=pytest.fail)
    assert source["assembly"] == "OldCat"
    assert legacy.requests == [species_catalogue(96), base + "/gtf/felis_catus/CHECKSUMS"]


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
    (_, source), = ProviderClient(client).reference_inventory(spec, diagnostic=pytest.fail)
    assert source == {
        "kind": "reference", "provider": "ensembl", "release": "2026-07", "assembly": "GCA_123456789.1",
        "annotation_provider": "ensembl", "build": "2025_06", "member": "geneset/genes.gtf.bgz",
    }
    assert inventory not in client.requests
    client.requests.clear()
    assert ProviderClient(client).locate_source(source) == LocatedSource(url, checksum="md5:" + "a" * 32)
    assert inventory in client.requests
    assert "https://www.ensembl.org/api/metadata/releases" not in client.requests
    with pytest.raises(DataError, match="has no public location"):
        ProviderClient(client).locate_source(source | {"build": "2026_10"})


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
    entry, = declarations(client, "gencode:47", "*.basic.annotation.*")
    source = entry["source"]
    assert source == {"kind": "reference", "provider": "gencode", "release": "47",
                      "member": "gencode.v47.basic.annotation.gtf.gz"}
    client.requests.clear()
    assert ProviderClient(client).locate_source(source) == LocatedSource(
        root + "/" + source["member"], checksum=f"md5:{checksum}",
    )
    assert client.requests == [root + "/MD5SUMS"]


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
    (_, source), = ProviderClient(client).reference_inventory(
        {"provider": "ensembl", "assembly": "Cat1", "release": "2026-07", "files": ["geneset/*.gtf.bgz"]},
        diagnostic=pytest.fail,
    )
    assert source == {
        "kind": "reference", "provider": "ensembl", "release": "2026-07", "assembly": "GCA_123456789.1",
        "annotation_provider": "ensembl", "build": "2026_03", "member": "geneset/genes.gtf.bgz",
    }
    assert ProviderClient(client).locate_source(source) == LocatedSource(
        root + "/geneset/genes.gtf.bgz", checksum="md5:" + "a" * 32,
    )


def test_numbered_member_lookup_uses_only_its_inventory_and_exact_filename(legacy, monkeypatch):
    entry, = declarations(legacy, "ensembl:116/felis_catus", "*chromosome.B.fa.gz")
    source = entry["source"]
    directory = source["member"].rsplit("/", 1)[0]
    inventory = f"{ensembl.FTP}/release-116/{directory}/CHECKSUMS"
    new_root = "https://mirror.example.org/moved"
    requests = []

    def moved(url, params=None):
        requests.append(url)
        assert url in (species_catalogue(116), inventory)
        destination = new_root + "/CHECKSUMS" if url == inventory else url
        return httpx.Response(200, text=legacy.documents[url], request=httpx.Request("GET", destination))

    monkeypatch.setattr(legacy, "get", moved)
    assert ProviderClient(legacy).locate_source(source) == LocatedSource(new_root + "/" + source["member"].split("/")[-1])
    assert requests == [species_catalogue(116), inventory]
    with pytest.raises(DataError, match="has no public location"):
        ProviderClient(legacy).locate_source(source | {"member": "fasta/felis_catus/dna/absent.fa.gz"})
    requests.clear()
    with pytest.raises(DataError, match="has no public location"):
        ProviderClient(legacy).locate_source(source | {"assembly": "F.catus.p8"})
    assert requests == [species_catalogue(116)]


def test_ensembl_bsd_inventory_is_not_a_transfer_checksum(legacy, tmp_path, monkeypatch):
    from mona import fetcher

    entry, = declarations(legacy, "ensembl:116/felis_catus", "*chromosome.B.fa.gz")
    data = b"Reference fixture"

    def transfer(request):
        expected = f"{ensembl.FTP}/release-116/{entry['source']['member']}"
        assert str(request.url) == expected
        return httpx.Response(200, stream=httpx.ByteStream(data))

    monkeypatch.setattr(fetcher, "_http_client", lambda *args, **kwargs: httpx.Client(
        transport=httpx.MockTransport(transfer),
    ))
    _, rows = fetcher.sync(tmp_path, {entry["out"]: entry["source"]}, locate=ProviderClient(legacy).locate_source)
    assert rows == [{"out": entry["out"], "status": "fetched"}]
    assert (tmp_path / entry["out"]).read_bytes() == data


@pytest.fixture
def reference_round_trip(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)

    def run(catalogue, query, expected_source_arg, source):
        monkeypatch.setattr(cli, "MetadataClient", lambda **kwargs: nullcontext(catalogue))
        assert cli.main(["search", query, "--file", source["member"]]) == 0
        result = capsys.readouterr()
        assert result.err == ""
        row, = DictReader(result.out.splitlines(), delimiter="\t")
        assert (row["source"], row["file"]) == (expected_source_arg, source["member"])
        selection = [row["source"], "--file", row["file"]]
        assert cli.main(["add", *selection, "--out", "added.gz"]) == 0
        assert cli.main(["add", "local.gz"]) == 0
        assert cli.main(["replace", "local.gz", *selection]) == 0
        assert read_manifest(tmp_path / "mona.toml") == {"added.gz": source, "local.gz": source}
        return row

    return run


def test_search_round_trip_for_gencode(reference_round_trip):
    member = "gencode.v47.basic.annotation.gtf.gz"
    catalogue = Catalogue({
        "https://www.gencodegenes.org/human/releases.html": (
            "<table><tr><td></td><td>47</td><td></td><td></td><td>GRCh38.p13</td></tr></table>"
        ),
        gencode.FTP + "/Gencode_human/release_47/MD5SUMS": "a" * 32 + "  " + member,
    })
    source = {"kind": "reference", "provider": "gencode", "release": "47", "member": member}
    reference_round_trip(catalogue, "gencode:47", "gencode:47", source)


def test_gencode_inventory_omits_unsafe_paths_and_syncs_valid_member(tmp_path, monkeypatch, capsys):
    from mona import fetcher, operations

    member = "gencode.v47.annotation.gtf.gz"
    data = b"reference data"
    digest = hashlib.md5(data, usedforsecurity=False).hexdigest()
    root = gencode.FTP + "/Gencode_human/release_47"
    catalogue = Catalogue({
        "https://www.gencodegenes.org/human/releases.html": (
            "<table><tr><td></td><td>47</td><td></td><td></td><td>GRCh38.p13</td></tr></table>"
        ),
        root + "/MD5SUMS": (
            f"{digest}  ../escape.gtf.gz\n{digest}  part:name.tsv\n{digest}  {member}\n"
        ),
    })

    def download(request):
        assert str(request.url) == f"{root}/{member}"
        return httpx.Response(200, stream=httpx.ByteStream(data))

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "MetadataClient", lambda **kwargs: nullcontext(catalogue))
    monkeypatch.setattr(operations, "MetadataClient", lambda **kwargs: nullcontext(catalogue))
    monkeypatch.setattr(fetcher, "_http_client", lambda *args, **kwargs: httpx.Client(
        transport=httpx.MockTransport(download),
    ))
    assert cli.main(["search", "gencode:47"]) == 0
    result = capsys.readouterr()
    row, = DictReader(result.out.splitlines(), delimiter="\t")
    assert (row["source"], row["file"]) == ("gencode:47", member)
    assert "part:name.tsv" in result.err
    assert cli.main(["add", row["source"], "--file", row["file"], "--out", "annotation.gz"]) == 0
    assert cli.main(["sync"]) == 0
    assert (tmp_path / "annotation.gz").read_bytes() == data


def test_search_round_trip_for_numbered_ensembl(legacy, reference_round_trip):
    member = "fasta/felis_catus/dna/Felis_catus.F.catus.dna.chromosome.A.fa.gz"
    source = {"kind": "reference", "provider": "ensembl", "release": "116", "species": "felis_catus",
              "assembly": "F.catus.p4", "member": member}
    reference_round_trip(legacy, "ensembl:116/felis_catus", "ensembl:116/felis_catus/F.catus.p4", source)


@pytest.mark.parametrize(("provider", "build"), [("ensembl", "2026_03"), ("refseq", "2026_04")])
def test_search_round_trip_for_integrated_ensembl(reference_round_trip, monkeypatch, capsys, provider, build):
    accession = "GCA_123456789.1"
    release = "2026-07"
    member = "geneset/genes.gtf.bgz"
    root = "GCA/123/456/789/1"
    builds = {provider: {build: {"paths": {"genebuild": f"{root}/{provider}/{build}/{member}"}}}
              for provider, build in (("ensembl", "2026_03"), ("refseq", "2026_04"))}
    catalogue = Catalogue({
        "https://www.ensembl.org/api/search/genomes/v3": {"matches": [], "meta": {"total_hits": 0}},
        f"{ensembl.INTEGRATED}/{release}.csv": (
            "assembly_accession,assembly_name,annotation_provider,geneset_updated,status\n"
            f"{accession},Display name,ensembl,2026-03-05,New\n"
            f"{accession},Display name,refseq,2026-04-05,New\n"
        ),
        f"{ensembl.ORGANISMS}/species.json": {"species": {"Felis_catus": {
            "scientific_name": "Felis catus", "taxid": 9685,
            "assemblies": {accession: {"name": "Display name", "genebuild_providers": builds}},
        }}},
    })
    source = {"kind": "reference", "provider": "ensembl", "release": release, "assembly": accession,
              "annotation_provider": provider, "build": build, "member": member}
    query = f"ensembl:{release}/{accession}"
    source_arg = f"{query}/{provider}/{build}"
    monkeypatch.setattr(cli, "MetadataClient", lambda **kwargs: nullcontext(catalogue))
    assert cli.main(["search", query, "--file", member]) == 0
    result = capsys.readouterr()
    assert result.err == ""
    rows = list(DictReader(result.out.splitlines(), delimiter="\t"))
    assert {(row["source"], row["file"], row["assembly"]) for row in rows} == {
        (f"{query}/refseq/2026_04", member, "Display name"), (f"{query}/ensembl/2026_03", member, "Display name"),
    }
    assert cli.main(["add", query, "--file", member]) == 2
    capsys.readouterr()
    row = reference_round_trip(catalogue, source_arg, source_arg, source)
    assert row["assembly"] == "Display name"
