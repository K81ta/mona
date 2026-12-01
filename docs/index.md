---
title: Home
hide:
  - navigation
  - toc
---

# Declarative dataset management for bioinformatics

Specify the reference genomes, gene annotations, and sequencing reads your analysis needs in `mona.toml`. mona records the selected files, content digests, and project-relative paths in `mona.lock`, so you can restore the same inputs when you rerun the analysis.

[Get started](getting-started/install.md){ .md-button .md-button--primary }
[GitHub](https://github.com/K81ta/mona){ .md-button }

## Why mona?

- **Search across archives.** Find reference files by species and release or look up reads by accession without building archive-specific download URLs.
- **Keep the exact selection.** The lock records archive members and run lists, even when the study later gains runs.
- **Resume and verify downloads.** mona uses aria2 to resume known-digest transfers, verifies file contents, and preserves existing files that conflict with the lock.
- **Use mona in pipelines.** Read tab-separated results, enumerate planned paths from the lock, and verify installed files offline.

## How it works

This manifest selects the human basic gene annotation from GENCODE release 46.

```toml title="mona.toml"
version = 3

[reference.genes]
provider = "gencode"
species = "human"
release = "46"
format = "gtf"
files = ["gencode.v46.basic.annotation.gtf.gz"]
```

**Lock the selection.** Run `mona lock` after writing or editing the manifest. If you use `mona add` instead, it registers the dataset in both files. Neither command transfers remote data. They record published MD5 or SHA-256 digests when available.

**Install the file.** If the lock contains a digest for every file, run `mona install` to restore the selected bytes, including the GTF at `data/genes/gencode.v46.basic.annotation.gtf.gz`. For a new selection with missing digests, use `mona install --pin` to record SHA-256 from the first complete source transfers.

## Supported data

| Data | What you specify | Files you can use |
| --- | --- | --- |
| Reference genomes | Ensembl species and release, or a RefSeq or GenBank assembly accession | Genomic FASTA |
| Gene annotations | A GENCODE release, Ensembl release, or NCBI assembly and annotation | GTF or GFF3, depending on the distribution |
| Sequencing reads | A run or study accession, or a GEO series or sample linked to sequencing runs | ENA FASTQ, original submitted files, or normalized SRA |
| Other project files | An HTTP, HTTPS, or FTP URL, or a project-relative file path | A downloaded file or a local file verified in place |

See [Supported data](reference/supported-data.md) for accession types and archive-specific selections.

## Documentation

- **[Getting started](getting-started/install.md)** — Install mona and [pin your first dataset](getting-started/first-dataset.md).
- **[Guides](guides/index.md)** — Select files for an analysis or [restore a dataset from a lock](guides/reproduce-a-dataset.md).
- **Reference** — Look up [commands and exit codes](commands.md), [manifest fields](manifest.md), or the [JSON lockfile format](reference/lockfile.md).
