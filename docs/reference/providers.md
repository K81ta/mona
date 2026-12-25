# Public archive providers

Use the `SOURCE` forms below with `mona search` to inspect evidence before resolving or acquiring files. Provider metadata can be incomplete when a record is private, withdrawn, missing distribution information, or temporarily unreachable. Pin exact distributions and members when the representation matters. Use `--details` for portable provider observations and their evidence, including assembly and release, known checksums and their basis, and sequencing layout and mate evidence. A file size appears as null when unknown.

| Provider | Example selector | Scope and constraints |
| --- | --- | --- |
| ENA and NCBI SRA | `reads:SRR1039508`, `ena:SRR1039508`, `ncbi:SRR1039508` | Run, Experiment, Sample, Study, BioSample, and BioProject selectors where supported by the archive. `ena_fastq`, `submitted`, and `sra` are distinct representations and can have different members and checksums. Controlled data requires separate authorization and provision. |
| GEO-linked sequencing | `geo:GSE60450` | Resolves linked Runs via archive metadata. Records can link to several GEO samples or series. Missing or conflicting links can leave the result partial. |
| GEO supplements | `geo-supp:GSE60450` | Metadata and file inventory for series (GSE) and sample (GSM) supplements. Use `--member` or a quoted glob for the exact file or bundle. Raw archives remain intact. |
| NCBI RefSeq and GenBank | `ncbi_refseq:GCF_000001405.40`, `ncbi_genbank:GCA_000001405.29` | Bare GCF and GCA accessions choose RefSeq and GenBank respectively. Use a versioned assembly accession with an exact member and, when available, a release for annotations. The assembly version fixes the assembly sequence. Files in current annotation directories can change independently. |
| Ensembl | `ensembl:homo_sapiens --release 116` | Numbered releases use species or assembly coordinates. Supported integrated releases use their build/assembly coordinates. Some archives list a BSD checksum and block count. mona uses them as evidence and measures SHA-256 to pin Content. |
| GENCODE | `gencode:46` | Release and exact file member. Set `--assembly` where release catalogs distinguish builds (for example, lifted distributions). Inspect the available files for each supported human or mouse release. |
| Zenodo | `zenodo:4249555 --member SRR1552444.fastq.gz` | Record ID or Zenodo DOI. Use concrete record and member for fixed Sources. A concept selector can resolve to a version, and restricted or embargoed files may be unavailable. |
| Direct URLs | `https://hgdownload.soe.ucsc.edu/goldenPath/hg38/chromosomes/chrM.fa.gz` | Portable anonymous HTTP, HTTPS, or FTP. Servers can omit lengths or checksums, deliver transient redirects, or serve a different representation later. Give a trusted expected digest where possible. |
| Local files | `local:reference/genome.fa` | Project-relative files for separate provision. Public verification requires a concrete working public Source. |

Read archives may establish file roles by metadata or filename evidence. Where the mate relationship, biological sample, or sequencing layout remains ambiguous, inspect the listing and consult the study's experimental records. NCBI, GENCODE, and Ensembl can expose different products for the same organism and assembly. Treat different compression and file representations as distinct Content.

TLS and redirect checks apply during transport. The public verification path restricts destinations and uses anonymous connections. Temporary signed links returned by supported public HTTPS endpoints are for that transfer and are kept outside portable definitions. Use `mona upstream --details` to inspect a known Source or adopted archive scope and use a reviewed update to adopt a changed definition.
