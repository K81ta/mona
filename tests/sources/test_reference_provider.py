from dataclasses import replace
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest

from mona.contracts.common import ExecutionPolicy, ProjectFiles
from mona.contracts.diagnostics import ErrorCode, OperationError
from mona.contracts.sources import (
    EvidenceBasis,
    Provider,
    ResolutionStatus,
    SearchQuery,
    UpstreamStatus,
)
from mona.core.intent import Intent, Request, write_intent
from mona.core.models import BsdChecksum, LogicalInput, Source
from mona.core.pending import PendingResolution
from mona.core.snapshot import RequestResolution
from mona.resolution.pending import PendingController, load_project
from mona.sources.archives import ensembl, gencode, ncbi
from mona.sources.common import MetadataClient
from mona.sources.reference_provider import (
    EnsemblProvider,
    GenBankProvider,
    GencodeProvider,
    RefSeqProvider,
    canonical_reference_request,
)
from mona.storage.journal import ProjectJournal

FIXTURES = Path(__file__).parents[1] / "fixtures" / "sources" / "references"
POLICY = ExecutionPolicy(allow_download=False, max_download_bytes=0)
REF = "GCF_002263795.3"
OLD_REF = "GCF_002263795.1"
GEN = "GCA_002263795.4"
CAT = "GCA_018350175.1"
CAT_ASSEMBLY = "F.catus_Fca126_mat1.0"
ANN = f"{REF}-RS_2024_12"
GENOME = "GRCh38.primary_assembly.genome.fa.gz"
GTF47 = "gencode.v47.annotation.gtf.gz"
CAT_GENOME = f"Felis_catus.{CAT_ASSEMBLY}.dna.toplevel.fa.gz"
CAT_GTF = "geneset/genes.gtf.bgz"
MD5 = "8b061e791e5225ced722d4012ac78dd7"
SHA256 = "1265bfa7775e1e3e7f4a8becfb1f4fb2f8bbec7ff7167377792feca3c8ede095"


class FrozenArchive:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, request):
        self.calls.append(request)
        url = str(request.url.copy_with(query=None))
        entry = self.routes.get((request.method, url), self.routes.get(url, 404))
        if request.method == "HEAD" and (request.method, url) not in self.routes:
            entry = 405
        if isinstance(entry, int):
            return httpx.Response(entry)
        if isinstance(entry, httpx.Response):
            return entry
        if str(request.url).find("dataset_report") >= 0:
            assert request.url.params["filters.assembly_source"] in {"refseq", "genbank"}
        if isinstance(entry, dict):
            return httpx.Response(200, json=entry)
        if isinstance(entry, Path):
            return httpx.Response(200, content=entry.read_bytes())
        return httpx.Response(200, text=entry)


def freeze(routes):
    archive = FrozenArchive(routes)
    return archive, MetadataClient(transport=httpx.MockTransport(archive))


def links(*filenames):
    return "".join(f'<a href="{quote(name)}">{name}</a>\n' for name in filenames)


def ncbi_directory(routes, root, *members):
    routes[root] = links(*members, "md5checksums.txt", "sha256checksums.txt")
    routes[root + "md5checksums.txt"] = "".join(f"{MD5}  ./{member}\n" for member in members)
    routes[root + "sha256checksums.txt"] = "".join(f"{SHA256}  ./{member}\n" for member in members)


def dataset_report(accession):
    return f"{ncbi.API}/accession/{accession}/dataset_report"


@pytest.fixture
def ncbi_routes():
    ref_parent = f"{ncbi.FTP}/GCF/002/263/795/"
    gen_parent = f"{ncbi.FTP}/GCA/002/263/795/"
    ref_dir = f"{REF}_ARS-UCD2.0/"
    old_dir = f"{OLD_REF}_ARS-UCD1.2/"
    gen_dir = f"{GEN}_ARS-UCD2.0/"
    routes = {
        dataset_report(REF): FIXTURES / "ncbi_refseq_reports.json",
        dataset_report(REF.split(".")[0]): FIXTURES / "ncbi_refseq_reports.json",
        dataset_report(GEN): FIXTURES / "ncbi_genbank_reports.json",
        ref_parent: links(ref_dir, old_dir),
        gen_parent: links(gen_dir),
    }
    ncbi_directory(routes, ref_parent + ref_dir, f"{REF}_genomic.fna.gz", f"{REF}_genomic.gtf.gz")
    ncbi_directory(routes, ref_parent + old_dir, f"{OLD_REF}_genomic.fna.gz")
    ncbi_directory(routes, gen_parent + gen_dir, f"{GEN}_genomic.fna.gz", f"{GEN}_genomic.gff.gz")
    ncbi_directory(routes, f"{ncbi.FTP}/annotation_releases/9913/{ANN}/", f"{REF}_genomic.gtf.gz")
    return routes


@pytest.fixture
def ensembl_routes():
    return {
        f"{ensembl.FTP}/release-116/species_EnsemblVertebrates.txt": FIXTURES / "ensembl_numbered.tsv",
        f"{ensembl.FTP}/release-116/fasta/felis_catus/dna/CHECKSUMS": FIXTURES / "ensembl_bsd.txt",
        f"{ensembl.FTP}/release-116/fasta/second_cat/dna/CHECKSUMS": "20001 10 genome.fa.gz\n",
        "https://www.ensembl.org/api/metadata/releases": FIXTURES / "ensembl_releases.json",
        "https://www.ensembl.org/api/search/genomes/v3": {"matches": [], "meta": {"total_hits": 0}},
        f"{ensembl.INTEGRATED}/2026-07.csv": FIXTURES / "ensembl_integrated.csv",
        f"{ensembl.ORGANISMS}/species.json": FIXTURES / "ensembl_integrated_species.json",
        f"{ensembl.ORGANISMS}/GCA/018/350/175/1/ensembl/2026_03/geneset/md5sum.txt": f"{MD5}  genes.gtf.bgz\n",
        f"{ensembl.ORGANISMS}/GCA/018/350/175/1/refseq/2026_04/geneset/md5sum.txt": f"{MD5}  genes.gtf.bgz\n",
    }


@pytest.fixture
def gencode_routes():
    return {
        "https://www.gencodegenes.org/human/releases.html": FIXTURES / "gencode_human.html",
        "https://www.gencodegenes.org/mouse/releases.html": FIXTURES / "gencode_mouse.html",
        f"{gencode.FTP}/Gencode_human/release_47/MD5SUMS": f"{MD5}  {GENOME}\n{MD5}  {GTF47}\n",
        f"{gencode.FTP}/Gencode_human/release_46/MD5SUMS": f"{MD5}  {GENOME}\n{MD5}  gencode.v46.annotation.gtf.gz\n",
        f"{gencode.FTP}/Gencode_human/release_19/MD5SUMS": f"{MD5}  GRCh37.p13.genome.fa.gz\n",
        f"{gencode.FTP}/Gencode_mouse/release_M36/MD5SUMS": f"{MD5}  gencode.vM36.annotation.gtf.gz\n",
    }


def test_refseq_assembly_and_archived_annotation_have_distinct_members(ncbi_routes):
    archive, client = freeze(ncbi_routes)
    with client:
        provider = RefSeqProvider(client)
        assert isinstance(provider, Provider)
        request = Request("cow", provider.name, accession=REF, assembly="ARS-UCD2.0",
                          release="2023-07-01", placement="reference", include=("*_genomic.*",))
        result = provider.resolve(request, policy=POLICY)
        assert result.status is ResolutionStatus.COMPLETE, result.diagnostics
        gtf, fasta = result.distributions
        assert fasta.source.distribution == f"assembly:{REF}"
        assert gtf.source.distribution == f"annotation:{REF}:{ANN}"
        assert gtf.source.metadata["version"] == ANN
        assert fasta.source.metadata["version"] == "3"
        assert fasta.source.metadata["assembly_accession"] == REF
        assert fasta.source.metadata["assembly"] == "ARS-UCD2.0"
        assert fasta.source.metadata["organism"] == "Bos taurus"
        for item in result.distributions:
            assert item.source.url is None
            assert item.source.checksums == {"sha256": SHA256, "md5": MD5}
            assert item.suggested_path == f"reference/{item.source.member}"
            assert {e.basis for e in item.evidence.checksums} == {EvidenceBasis.CURRENT_UPSTREAM}
            assert item.evidence.current_version_confirmed and item.evidence.immutable_version
        location, = provider.locate(gtf.source, policy=POLICY, public_only=True)
        assert location.url == f"{ncbi.FTP}/annotation_releases/9913/{ANN}/{gtf.source.member}"
        assert location.url not in repr(location)
        assert {request.method for request in archive.calls} == {"GET"}


def test_refseq_floating_accession_is_separate_from_fixed_release(ncbi_routes):
    archive, client = freeze(ncbi_routes)
    with client:
        provider = RefSeqProvider(client)
        base = Request("cow", provider.name, accession=REF.split(".")[0], include=("*.fna.gz",))
        floating = provider.resolve(base, policy=POLICY).distributions
        assert {dist.source.accession for dist in floating} == {REF}
        fixed = provider.resolve(replace(base, release="2018-04-01"), policy=POLICY).distributions
        assert {dist.source.accession for dist in fixed} == {OLD_REF}
        assert {request.url.params.get("filters.assembly_version") for request in archive.calls
                if request.url.host == "api.ncbi.nlm.nih.gov"} == {"all_assemblies"}


def test_genbank_portable_annotation_lookup_keeps_full_upstream_version(ncbi_routes):
    _, client = freeze(ncbi_routes)
    with client:
        provider = GenBankProvider(client)
        request = Request("cow", provider.name, accession=GEN, include=("*.gff.gz",))
        item, = provider.resolve(request, policy=POLICY).distributions
        assert item.source.metadata["version"] == "Submitter annotation release A"
        assert item.source.distribution.startswith(f"annotation:{GEN}:text:")
        assert not item.evidence.immutable_version
        source = Source.from_dict(item.source.to_dict())
        location, = provider.locate(source, policy=POLICY, public_only=True)
        assert location.url.endswith(f"/{GEN}_genomic.gff.gz")
        current, = provider.inspect((source,), policy=POLICY)
        assert current.status is UpstreamStatus.AVAILABLE, current.diagnostics


def test_numbered_ensembl_preserves_assembly_and_bsd_without_identity_claim(ensembl_routes):
    _, client = freeze(ensembl_routes)
    with client:
        provider = EnsemblProvider(client)
        member = f"fasta/felis_catus/dna/{CAT_GENOME}"
        request = Request("cat", provider.name, accession="felis_catus", release="116", assembly=CAT,
                          members=(member, "absent.fa.gz"))
        result = provider.resolve(request, policy=POLICY)
        assert result.status is ResolutionStatus.PARTIAL, result.diagnostics
        assert ErrorCode.RESOLUTION_INCOMPLETE in {entry.code for entry in result.diagnostics}
        item, = result.distributions
        assert item.source.distribution == f"numbered:116:felis_catus:{CAT_ASSEMBLY}"
        assert item.source.metadata["assembly_accession"] == CAT
        assert item.source.metadata["assembly"] == CAT_ASSEMBLY
        assert not item.source.checksums and not item.evidence.checksums
        assert item.source.bsd_checksum == item.evidence.bsd_checksum == BsdChecksum(18930, 27)
        assert Source.from_dict(item.source.to_dict()) == item.source
        assert item.evidence.size is None
        assert provider.numbered_inventory_checksum(item.source, policy=POLICY) == BsdChecksum(18930, 27)
        assert provider.numbered_inventory_checksum(replace(item.source, accession="GCA_100000001.1"), policy=POLICY) is None
        observation, = provider.inspect((item.source,), policy=POLICY)
        assert observation.status is UpstreamStatus.AVAILABLE, observation.diagnostics
        assert not observation.current.evidence.checksums


def test_ensembl_numbered_search_distinguishes_species_without_an_assembly_accession(ensembl_routes):
    _, client = freeze(ensembl_routes)
    with client:
        provider = EnsemblProvider(client)
        first = provider.search(SearchQuery("116", limit=1), policy=POLICY)
        assert first.next_cursor == "1"
        second = provider.search(SearchQuery("116", limit=1, cursor=first.next_cursor), policy=POLICY)
        assert second.next_cursor is None
        assert {hit.accession for hit in first.hits + second.hits} == {CAT, "second_cat"}
        result = provider.resolve(Request("cat", provider.name, release="116", accession="second_cat"),
                                  policy=POLICY)
        item, = result.distributions
        assert item.source.metadata["assembly"] == "Cat2"
        assert "assembly_accession" not in item.source.metadata


def test_ensembl_integrated_build_is_pinned_on_same_member_name(ensembl_routes):
    archive, client = freeze(ensembl_routes)
    with client:
        provider = EnsemblProvider(client)
        request = Request("cat", provider.name, assembly=CAT, members=(CAT_GTF,))
        ambiguous = provider.resolve(request, policy=POLICY)
        assert ambiguous.status is ResolutionStatus.UNKNOWN
        assert ambiguous.diagnostics[0].code is ErrorCode.SOURCE_AMBIGUOUS
        unit = f"integrated:2026-07:{CAT}:ensembl:2026_03"
        selection = replace(request, release="2026-07", distribution=unit)
        item, = provider.resolve(selection, policy=POLICY).distributions
        assert item.source.distribution == unit
        assert item.source.metadata["version"] == "2026_03"
        assert item.source.metadata["release"] == "2026-07"
        assert item.source.checksums == {"md5": MD5}
        location, = provider.locate(item.source, policy=POLICY, public_only=True)
        assert location.url.endswith("/ensembl/2026_03/geneset/genes.gtf.bgz")
        assert not any("2026_08" in str(call.url) for call in archive.calls)


def test_gencode_version_and_assembly_selectors_keep_archive_identity(gencode_routes, tmp_path):
    archive, client = freeze(gencode_routes)
    with client:
        provider = GencodeProvider(client)
        first = Request("genome", provider.name, assembly="GRCh38", members=(GENOME,))
        old = replace(first, accession="v46", release="v46")
        new_item, = provider.resolve(first, policy=POLICY).distributions
        old_item, = provider.resolve(old, policy=POLICY).distributions
        assert new_item.source.distribution == "gencode:human:47"
        assert old_item.source.distribution == "gencode:human:46"
        assert old_item.source.metadata["assembly"] == "GRCh38.p14"
        assert len(provider.search(SearchQuery("GRCh37"), policy=POLICY).hits) == 1
        assert provider.search(SearchQuery("vM36"), policy=POLICY).hits[0].accession == "M36"
        location, = provider.locate(old_item.source, policy=POLICY, public_only=True)
        assert location.url.endswith(f"/release_46/{GENOME}")
        assert not any(call.url.path.endswith((".gtf.gz", ".fa.gz")) and call.method == "GET"
                       for call in archive.calls)
        canonical = canonical_reference_request(old, old_item.source)
        assert (canonical.accession, canonical.assembly, canonical.release) == ("46", "GRCh38.p14", "46")
        original = Intent((old,))
        source_input = LogicalInput("reference", old_item.suggested_path, (old_item.source,), role="genome")
        files = ProjectFiles(tmp_path)
        transaction = ProjectJournal()
        write_intent(tmp_path / "mona.toml", original)
        equivalent = replace(old, accession="gencode.v46", release="V46", assembly="grch38")
        assert equivalent.fingerprint == old.fingerprint
        assert canonical.fingerprint != old.fingerprint
        adopted = PendingResolution(
            (source_input,), (RequestResolution(old.key, old.fingerprint, (source_input.id,)),), original.fingerprint,
        )
        PendingController(transaction).adopt(load_project(files, transaction), adopted)
        assert load_project(files, transaction).pending == adopted


def test_integrated_unverified_inventory_keeps_other_resolved_reference_members(ensembl_routes):
    invalid_inventory = f"{ensembl.ORGANISMS}/GCA/018/350/175/1/refseq/2026_04/geneset/md5sum.txt"
    ensembl_routes[invalid_inventory] = "invalid inventory\n"
    _, client = freeze(ensembl_routes)
    with client:
        provider = EnsemblProvider(client)
        request = Request("cat", provider.name, release="2026-07", assembly=CAT, members=(CAT_GTF,))
        result = provider.resolve(request, policy=POLICY)
        assert result.status is ResolutionStatus.PARTIAL
        item, = result.distributions
        assert item.source.distribution == f"integrated:2026-07:{CAT}:ensembl:2026_03"
        assert result.diagnostics[0].code is ErrorCode.SOURCE_UNVERIFIED


def test_gencode_mapped_release_keeps_distinct_assembly_and_distribution(gencode_routes):
    lifted = "GRCh37_mapping/gencode.v47lift37.annotation.gtf.gz"
    genome = "GRCh37_mapping/GRCh37.primary_assembly.genome.fa.gz"
    root = f"{gencode.FTP}/Gencode_human/release_47"
    gencode_routes[root + "/MD5SUMS"] += f"{MD5}  {lifted}\n"
    gencode_routes[root + "/GRCh37_mapping/MD5SUMS"] = f"{MD5}  gencode.v47lift37.annotation.gtf.gz\n"
    page = "https://www.gencodegenes.org/human/release_47lift37.html"
    gencode_routes[page] = FIXTURES / "gencode_human_47lift37.html"
    archive, client = freeze(gencode_routes)
    with client:
        provider = GencodeProvider(client)
        request = Request("reference", provider.name, release="47")
        native = provider.resolve(request, policy=POLICY)
        assert {item.source.member for item in native.distributions} == {GENOME, GTF47}
        assert {item.source.metadata["assembly"] for item in native.distributions} == {"GRCh38.p14"}
        mapped = provider.resolve(replace(request, release="v47lift37"), policy=POLICY)
        assert mapped.status is ResolutionStatus.COMPLETE, mapped.diagnostics
        observed = {item.source.member: item.source for item in mapped.distributions}
        assert set(observed) == {lifted, genome}
        for source in observed.values():
            assert source.accession == "47lift37" and source.distribution == "gencode:human:47lift37"
            assert source.metadata["assembly"] == "GRCh37"
            assert source.metadata["assembly_accession"] == "GCA_000001405.1"
        assert observed[lifted].checksums == {"md5": MD5}
        assert observed[genome].checksums == {}
        exact = replace(request, distribution="gencode:human:47lift37", members=(lifted,))
        selected, = provider.resolve(exact, policy=POLICY).distributions
        assert selected.source == observed[lifted]
        by_assembly = replace(request, assembly="GRCh37", members=(lifted,))
        assert provider.resolve(by_assembly, policy=POLICY).distributions == (selected,)
        assert provider.search(SearchQuery("47lift37"), policy=POLICY).hits[0].accession == "47lift37"
        location, = provider.locate(selected.source, policy=POLICY, public_only=True)
        assert location.url == f"{root}/{lifted}"
        observation, = provider.inspect((selected.source,), policy=POLICY)
        assert observation.status is UpstreamStatus.AVAILABLE
        assert observation.current.source == selected.source
        wrong = replace(selected.source, accession="47", distribution="gencode:human:47")
        with pytest.raises(OperationError) as error:
            provider.locate(wrong, policy=POLICY)
        assert error.value.diagnostic.code is ErrorCode.INVALID_ARGUMENT
        assert not any(call.url.path.endswith((".gtf.gz", ".fa.gz")) and call.method == "GET"
                       for call in archive.calls)


def test_reference_inspection_detects_changes_and_uses_metadata_only(gencode_routes):
    archive, client = freeze(gencode_routes)
    with client:
        provider = GencodeProvider(client)
        request = Request("gtf", provider.name, release="47", members=(GTF47,))
        source = provider.resolve(request, policy=POLICY).distributions[0].source
        updated = "a" * 32
        root = f"{gencode.FTP}/Gencode_human/release_47"
        archive.routes[root + "/MD5SUMS"] = f"{updated}  {GTF47}\n"
        archive.routes[("HEAD", f"{root}/{GTF47}")] = httpx.Response(200, headers={"Content-Length": "321"})
        changed, = provider.inspect((source,), policy=POLICY)
        assert changed.status is UpstreamStatus.CHECKSUM_CHANGED, changed.diagnostics
        assert changed.current.evidence.size == 321
        assert changed.current.source.checksums == {"md5": updated}
        assert archive.calls[-1].headers["accept-encoding"] == "identity"
        archive.routes[root + "/MD5SUMS"] = 410
        gone, = provider.inspect((source,), policy=POLICY)
        assert gone.status is UpstreamStatus.DISTRIBUTION_REMOVED


def test_reference_offline_and_denied_operations_return_structured_diagnostics(gencode_routes):
    archive, client = freeze(gencode_routes)
    with client:
        provider = GencodeProvider(client)
        request = Request("gtf", provider.name, release="47")
        source = Source("gencode", "47", "gencode:human:47", GTF47)
        offline = ExecutionPolicy(offline=True)
        assert provider.resolve(request, policy=offline).diagnostics[0].code is ErrorCode.OFFLINE
        assert provider.search(SearchQuery("47"), policy=offline).diagnostics[0].code is ErrorCode.OFFLINE
        assert provider.inspect((source,), policy=offline)[0].diagnostics[0].code is ErrorCode.OFFLINE
        with pytest.raises(OperationError) as error:
            provider.locate(source, policy=offline)
        assert error.value.diagnostic.code is ErrorCode.OFFLINE
        assert archive.calls == []
        archive.routes[f"{gencode.FTP}/Gencode_human/release_47/MD5SUMS"] = 403
        denied = provider.resolve(request, policy=POLICY)
        assert denied.status is ResolutionStatus.UNAVAILABLE
        assert denied.diagnostics[0].code is ErrorCode.PRIVACY_RESTRICTION
        assert "gencode" not in denied.diagnostics[0].message
