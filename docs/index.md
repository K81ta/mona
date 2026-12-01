---
title: Home
hide:
  - navigation
  - toc
---

# Declarative dataset management for bioinformatics

Declare reference genomes, gene annotations, sequencing reads, direct downloads, and unpublished local files in one `mona.toml`. mona records the selected files, expected digests, and project-relative paths in `mona.lock`, so another researcher can restore the same inputs in a separate checkout. Supply unpublished data separately.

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

**Lock the selection.** Use `mona lock` for new or removed declarations and `mona lock --refresh NAME` for edits to a previously locked input. `mona add` registers a new dataset in both files. These commands use metadata for remote inputs. They record published MD5 or SHA-256 digests when available, or a user-declared expectation for a direct URL.

**Install the file.** If the lock contains a digest for every file, run `mona install` to restore the selected bytes, including the GTF at `data/genes/gencode.v46.basic.annotation.gtf.gz`. For a new selection with missing digests, use `mona install --pin` to record SHA-256 from the first complete source transfers.

## Supported data

| Data | What you specify | Files you can use |
| --- | --- | --- |
| Reference genomes | Ensembl species and release, or a RefSeq or GenBank assembly accession | Genomic FASTA |
| Gene annotations | A GENCODE release, Ensembl release, or NCBI assembly and annotation | GTF or GFF3, depending on the distribution |
| Sequencing reads | A run or study accession, or a GEO series or sample linked to sequencing runs | ENA FASTQ, original submitted files, or normalized SRA |
| Other project files | An HTTP, HTTPS, or FTP URL, or one or more explicit project-relative paths | A downloaded file or local files verified in place |

See [Supported data](reference/supported-data.md) for accession types and archive-specific selections.

## Documentation

- **[Getting started](getting-started/install.md)** — Install mona and [pin your first dataset](getting-started/first-dataset.md).
- **[Guides](guides/index.md)** — Select files for an analysis or [restore a dataset from a lock](guides/reproduce-a-dataset.md).
- **Reference** — Look up [commands and exit codes](commands.md), the [manifest schema](manifest.md), or the [lockfile schema](reference/lockfile.md).
- **[Product specification](project/product-specification.md)** — Read the rules for locking, installation, and v1.x compatibility.
