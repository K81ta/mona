---
title: Home
hide:
  - navigation
  - toc
---

# Declarative dataset management for bioinformatics

With mona, you specify the reference genomes, gene annotations, and sequencing reads your analysis needs in `mona.toml`. mona records the selected files, their checksums, and their project-relative paths in `mona.lock`, so you can restore the same inputs when you rerun your analysis.

[Get started](getting-started/install.md){ .md-button .md-button--primary }
[GitHub](https://github.com/K81ta/mona){ .md-button }

## Why mona?

- **Search across archives.** Use `mona search` to find files by species and release or look up reads by accession, without building archive-specific download URLs.
- **Pin the files you select.** A lockfile keeps the exact filenames and run list for your analysis, even when an archive later adds runs to a study.
- **Resume and verify downloads.** mona uses aria2 to resume interrupted transfers, verifies file checksums, and stops if an existing file conflicts with the lock.
- **Use mona in pipelines.** Scripts can read tab-separated search results and use command exit codes to distinguish invalid inputs from transfer or verification errors.

## How it works

This manifest selects the human basic gene annotation from GENCODE release 46.

```toml title="mona.toml"
version = 2

[reference.genes]
provider = "gencode"
species = "human"
release = "46"
format = "gtf"
file = "gencode.v46.basic.annotation.gtf.gz"
```

**Lock the selection.** `mona lock` records the matching file's URL, checksum, and destination in `mona.lock`. It uses a published MD5 or SHA-256 checksum when available, or downloads the file to compute SHA-256.

**Install the file.** `mona install` checks that the manifest matches the lock. It verifies the file at `data/genes/gencode.v46.basic.annotation.gtf.gz` and downloads it if missing.

## Supported data

| Data | What you specify | Files you can use |
| --- | --- | --- |
| Reference genomes | Ensembl species and release, or a RefSeq or GenBank assembly accession | Genomic FASTA |
| Gene annotations | A GENCODE release, Ensembl release, or NCBI assembly and annotation | GTF or GFF3, depending on the distribution |
| Sequencing reads | A run or study accession, or a GEO series or sample linked to sequencing runs | ENA FASTQ, original submitted files, or SRA archives |
| Other project files | An HTTP, HTTPS, or FTP URL, or a project-relative file path | A downloaded file or a local file verified in place |

See [Supported data](reference/supported-data.md) for accession types and archive-specific selections.

## Documentation

- **[Getting started](getting-started/install.md)** — Install mona and [pin your first dataset](getting-started/first-dataset.md).
- **[Guides](guides/index.md)** — Find a reference sequence, select an annotation, or fetch reads for an accession.
- **Reference** — Look up [commands and exit codes](commands.md), [manifest fields](manifest.md), or [lockfile and cache behavior](reference/lockfile.md).
