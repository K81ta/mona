---
title: Home
hide:
  - navigation
  - toc
---

# Declarative data lockfiles for bioinformatics

<div class="mona-intro" markdown="block">

`mona` pins bioinformatics input datasets to project-relative paths using two plain-text files: `mona.toml` declares where each file comes from and where it belongs, and `mona.lock` records its byte size and SHA-256 digest. Large sequence and reference files stay separate from your code while Snakemake, Nextflow, and custom scripts read the exact same paths across environments—without hosting a data mirror or synchronizing a global cache.

`mona` is in `v0.x` development; releases may introduce backward-incompatible changes to CLI flags or project file schemas.

<p class="mona-actions" markdown="span">[Get started](getting-started/index.md){ .md-button .md-button--primary } [GitHub](https://github.com/K81ta/mona){ .md-button }</p>

</div>

## Highlights

- 📦 **Unified manifest for public and private data** — Search and declare ENA/SRA reads, GEO-linked runs, Ensembl/GENCODE/RefSeq references, Zenodo records, direct URLs, and unpublished `local` files in a single `mona.toml`.
- 🔄 **Zero pipeline edits after publication** — Switch a FASTQ's `source` from `local` to its archive entry while keeping `out` unchanged, and verify byte-for-byte identity against your original files.
- 🔒 **Offline byte-level verification** — Run `mona check` to verify file sizes and SHA-256 digests on disk without network access, hashing compressed `.gz` files directly without decompressing.
- 🧩 **Fits existing workflows** — Pair `mona.toml` and `mona.lock` with Git, Pixi or Conda, and Snakemake or Nextflow without managing a separate data server.

## Comparison with data-storage tools

| Tool | Storage model | Best fit |
| --- | --- | --- |
| **mona** | Resolves public archives directly and verifies exact bytes on disk; no remote storage server or cache | Reproducible input datasets from ENA/SRA/GEO, Ensembl, GENCODE, RefSeq, Zenodo, URLs, and separately transferred `local` files |
| **Git LFS** | Tracks large binaries via Git pointers backed by an LFS server | Binary assets hosted in a dedicated LFS store |
| **DVC** | Pushes versioned data and artifacts to user-managed object storage (S3, GCS, SSH) | Team-hosted private artifacts and intermediate pipeline outputs |
