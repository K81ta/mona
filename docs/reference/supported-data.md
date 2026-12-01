# Supported data

## Reference genomes and gene annotations

| Source | Identify the data | Typical selection |
| --- | --- | --- |
| NCBI RefSeq | Assembly accession beginning with `GCF_` | Choose the assembly version and a matching distribution file. |
| NCBI GenBank | Assembly accession beginning with `GCA_` | Choose the assembly version and a matching distribution file. |
| Ensembl | Species and numbered or calendar release | [Select a reference FASTA](../guides/ensembl-fasta.md). |
| GENCODE | Human or mouse and release label | [Select a GTF annotation](../guides/gencode-gtf.md). |

Available formats depend on the release and distribution. [Provider identifiers, release filters and filename patterns](../manifest.md#reference-packages)

## Sequencing reads

Start with a run, experiment, study, BioProject, BioSample, GEO series or GEO sample accession. For GEO, mona follows links to public sequencing runs. Use `mona search reads` to check formats for a particular accession.

| Format | Files |
| --- | --- |
| `ena_fastq` | FASTQ files distributed by ENA |
| `submitted` | Original submitted files in the available archive format |
| `sra` | SRA Normalized archives |

[Look up accession prefixes](../commands.md#search-public-data) · [Get reads and estimate download size](../guides/sequencing-reads.md)

## Project inputs

Use `local` for files supplied with a project and `url` for HTTP, HTTPS or FTP downloads. [Manifest examples](../manifest.md#local-and-url-packages)
