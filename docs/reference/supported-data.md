# Supported data

## Reference genomes and gene annotations

| Source | Identify the data | Typical selection |
| --- | --- | --- |
| NCBI RefSeq | Versioned assembly accession beginning with `GCF_` | [Select a genomic FASTA](../guides/reference-data.md#i-have-an-ncbi-assembly-accession) or an annotation release and its GTF or GFF3. |
| NCBI GenBank | Versioned assembly accession beginning with `GCA_` | [Select a genomic FASTA](../guides/reference-data.md#i-have-an-ncbi-assembly-accession) or available annotation files. |
| Ensembl | Species and numbered or calendar release | [Select a reference FASTA](../guides/reference-data.md#i-have-an-ensembl-species-and-release). |
| GENCODE | Human or mouse and release label | [Select a GTF annotation](../guides/reference-data.md#i-have-a-gencode-release-and-annotation-set). |

Available formats depend on the release and distribution. [Provider identifiers, release filters, and filename patterns](manifest.md#reference-datasets)

## Sequencing reads

Start with a run, experiment, study, archive sample, BioProject, BioSample, GEO series, or GEO sample accession. For GEO, mona follows the requested samples' relations to public sequencing runs. For each selected run, mona retains every member of the requested distribution.

| Format | Files |
| --- | --- |
| `ena_fastq` | FASTQs distributed by ENA, including extra unpaired files when present. This is the default. |
| `submitted` | Original submitted files from ENA or NCBI SRA when the complete set is directly and publicly retrievable. A run requiring delivery to a user-provided cloud bucket is unavailable in this format. |
| `sra` | Normalized SRA files from ENA or NCBI SRA. mona excludes SRA Lite and requester-paid locations. |

[Look up accession prefixes](commands.md#search-public-data) · [Find reads and estimate download size](../guides/sequencing-reads.md)

## Project inputs

Use `local` for files supplied separately at one or more explicit project-relative paths. Use `url` for direct HTTP, HTTPS, or FTP downloads such as GEO supplementary files, release-specific UCSC files, or files from a specific Zenodo record version. You can declare an expected MD5 or SHA-256 for a direct URL. mona installs the original distribution bytes without changing the file format. [Share public and local inputs](../guides/local-and-urls.md) · [Local and URL declaration examples](manifest.md#local-and-url-datasets)
