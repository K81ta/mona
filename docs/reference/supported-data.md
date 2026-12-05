# Find supported data

Match your input to its source. Declare one project-relative output path and concrete source for each file.

## Get reference genomes and gene annotations { #reference-formats }

| Source | Identify a distribution | Select a file |
| --- | --- | --- |
| NCBI RefSeq · `ncbi_refseq` | Versioned `GCF_` assembly, optionally an annotation release | [Get a genomic FASTA](../guides/reference-data.md#ncbi-genome), GTF, or GFF3 when the distribution offers it. |
| NCBI GenBank · `ncbi_genbank` | Versioned `GCA_` assembly | [Get the assembly FASTA](../guides/reference-data.md#ncbi-genome) or select an available annotation. |
| Ensembl · `ensembl` | Species and numbered or calendar release | [Get a chromosome FASTA](../guides/reference-data.md#ensembl-chromosome) or search the release for an annotation. |
| GENCODE · `gencode` | Human or mouse and release label | [Get a gene annotation](../guides/reference-data.md#gencode-gtf). |

Search one distribution, then copy the `file` value into `--file`. [Write reference selectors](manifest.md#reference-selectors)

## Choose a sequencing read distribution { #read-formats }

| Identifier in hand | Accepted prefixes |
| --- | --- |
| Run, experiment, or study | `SRR` / `ERR` / `DRR`, `SRX` / `ERX` / `DRX`, `SRP` / `ERP` / `DRP` |
| Archive sample | `SRS`, `ERS`, `DRS` |
| BioProject or BioSample | `PRJNA`, `PRJEB`, `PRJDB`, `SAMN`, `SAMEA`, `SAMD` |
| GEO series or sample linked to public runs | `GSE`, `GSM` |

| Format | Files restored for each run |
| --- | --- |
| `ena_fastq` (default) | FASTQs distributed by ENA, including extra unpaired files when present. |
| `submitted` | Original submitted files from ENA or NCBI SRA when the complete set can be retrieved directly. A run requiring a user-provided cloud bucket reports `unavailable`. |
| `sra` | Normalized SRA files from ENA or NCBI SRA. Eligible locations exclude SRA Lite and requester-paid transfers. |

[Get FASTQs from a run](../guides/sequencing-reads.md#run-fastq) · [Find public runs linked to GEO](../guides/sequencing-reads.md#geo-reads)

## Register a directly hosted or local file

| Start with | Declare | What to expect |
| --- | --- | --- |
| A shareable HTTP, HTTPS, or FTP URL, such as a GEO supplementary file or a UCSC table | `kind = "url"` | Restore the original bytes. Optionally supply a published MD5 or SHA-256. [Download by URL](../guides/local-and-urls.md#direct-url) |
| One project-relative file or an explicit list, such as an unpublished R1/R2 pair | `kind = "local"` | Supply the files separately. Verify each SHA-256 in place. [Register local FASTQs](../guides/local-and-urls.md#local-fastq) |
