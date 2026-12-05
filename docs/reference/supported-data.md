# Find supported data

Start with the archive accession, release, URL, or local file you have. mona records one recipe per file, so each mate or distribution member has its own output path.

## Get reference genomes and gene annotations

| Provider | Identifier to start with | Available members and guide |
| --- | --- | --- |
| NCBI RefSeq · `ncbi_refseq` | Versioned `GCF_` assembly accession, optionally with an annotation release | Genomic FASTA and published annotation files such as GFF3 or GTF, depending on the distribution. [Get a genome from an NCBI assembly](../guides/reference-data.md#get-a-genome-from-an-ncbi-assembly) |
| NCBI GenBank · `ncbi_genbank` | Versioned `GCA_` assembly accession | Assembly FASTA and published annotations where available. [Get a genome from an NCBI assembly](../guides/reference-data.md#get-a-genome-from-an-ncbi-assembly) |
| Ensembl · `ensembl` | Species or assembly and a numbered or calendar release | Genome or chromosome FASTA and annotations from the selected release. [Get a chromosome from Ensembl](../guides/reference-data.md#get-a-chromosome-from-an-ensembl-release) |
| GENCODE · `gencode` | Human or mouse and a release label, such as `46` or `M36` | Reference sequences and annotations published for that release. [Get a GENCODE gene annotation](../guides/reference-data.md#get-a-gencode-gene-annotation) |

Use the provider catalog to select one distribution and its exact members. [Reference source fields](manifest.md#select-reference-files)

## Choose a sequencing read distribution

| Identifier you have | Accepted prefixes | Guide |
| --- | --- | --- |
| Run | `SRR`, `ERR`, `DRR` | [Get FASTQs from one run](../guides/sequencing-reads.md#get-fastq-files-from-a-run) |
| Experiment | `SRX`, `ERX`, `DRX` | [Choose a read distribution](../guides/sequencing-reads.md) |
| Study | `SRP`, `ERP`, `DRP` | [Choose a read distribution](../guides/sequencing-reads.md) |
| Archive sample | `SRS`, `ERS`, `DRS` | [Choose a read distribution](../guides/sequencing-reads.md) |
| BioProject | `PRJNA`, `PRJEB`, `PRJDB` | [Choose a read distribution](../guides/sequencing-reads.md) |
| BioSample | `SAMN`, `SAMEA`, `SAMD` | [Choose a read distribution](../guides/sequencing-reads.md) |
| GEO series or sample | `GSE`, `GSM` | [Find sequencing runs linked to GEO](../guides/sequencing-reads.md#find-sequencing-runs-from-geo) |

A GEO accession leads to the linked public sequencing runs. It does not select GEO supplementary files. Register a supplementary file with its direct URL.

| Format | Archive | Files available for each run |
| --- | --- | --- |
| `ena_fastq` (default) | ENA | ENA-distributed FASTQs, including extra unpaired files when present. |
| `submitted` | ENA, then NCBI SRA if needed | Original submitted files when all members can be retrieved directly. Files requiring a user-provided cloud bucket are unavailable. |
| `sra` | ENA, then NCBI SRA if needed | Normalized SRA files. SRA Lite, controlled-access locations, and requester-paid transfers are excluded. |

Availability varies by run and format. The manifest records the archive that serves each member and the full run accession, even when you start with a broader identifier. [Read source fields](manifest.md#select-sequencing-reads)

## Register a directly hosted or local file

| Start with | Source kind | Guide |
| --- | --- | --- |
| A shareable HTTP, HTTPS, or FTP URL for one file, such as a GEO supplementary file or a UCSC table | `url`. The bytes come from that URL. You can specify the expected MD5 or SHA-256. | [Download by URL](../guides/local-and-urls.md#download-a-file-from-a-direct-url) |
| One or more separately supplied files, such as unpublished reads | `local`. Place each file at its own project-relative path. | [Register local FASTQs](../guides/local-and-urls.md#register-local-r1r2-fastqs) |
| A combination of public and private inputs | Use each file's own source kind. | [Use a public reference with separately supplied reads](../guides/local-and-urls.md#restore-a-public-reference-alongside-private-reads) |
