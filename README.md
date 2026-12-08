# mona: Declarative Data Lockfiles for Bioinformatics

[![Tests](https://github.com/K81ta/mona/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/K81ta/mona/actions/workflows/tests.yml?query=branch%3Amain)
[![Latest release](https://img.shields.io/github/v/release/K81ta/mona)](https://github.com/K81ta/mona/releases/latest)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)](https://github.com/K81ta/mona/blob/main/pyproject.toml)
[![MIT license](https://img.shields.io/badge/license-MIT-green)](https://github.com/K81ta/mona/blob/main/LICENSE)

📖 **[Documentation](https://k81ta.github.io/mona/)**

## Overview

`mona` is a command-line tool that pins bioinformatics input datasets to project-relative paths using two plain-text files: `mona.toml` declares where each file comes from and where it belongs, and `mona.lock` records its byte size and SHA-256 digest. Large sequence and reference files stay separate from your code while Snakemake, Nextflow, and custom scripts read the exact same paths across environments—without hosting a data mirror or synchronizing a global cache.

## Highlights

- 📦 **Unified manifest for public and private data** — Search and declare ENA/SRA reads, GEO-linked runs, Ensembl/GENCODE/RefSeq references, Zenodo records, direct URLs, and unpublished `local` files in a single `mona.toml`.
- 🔄 **Zero pipeline edits after publication** — Switch a FASTQ's `source` from `local` to its archive entry while keeping `out` unchanged, and verify byte-for-byte identity against your original files.
- 🔒 **Offline byte-level verification** — Run `mona check` to verify file sizes and SHA-256 digests on disk without network access, hashing compressed `.gz` files directly without decompressing.
- 🧩 **Fits existing workflows** — Pair `mona.toml` and `mona.lock` with Git and Pixi or Conda so code, software, and input data travel together.

## Status

`mona` is in `v0.x` development. Releases may introduce backward-incompatible changes to CLI flags or project file schemas. Version 0.7.0 uses format 6 for `mona.toml` and `mona.lock`.

## Installation

Requires Python 3.11 or later.

| Tool | Command |
| --- | --- |
| Pixi | `pixi add --pypi mona-biodata` |
| uv | `uv tool install mona-biodata` |
| pip | `pip install mona-biodata` |
| From GitHub | `uv tool install git+https://github.com/K81ta/mona.git` |

Pin the `mona-biodata` version in reproducible environments.

## Usage

### 1. Declare and lock public and local inputs

Initialize a project, register public archives alongside unpublished local files already at the paths your pipeline reads, fetch missing remote files, and lock their sizes and SHA-256 digests:

```sh
mona init

# Register a versioned reference and public sequencing reads
mona add ensembl:116/homo_sapiens \
  --glob '*.dna.chromosome.MT.fa.gz' --out refs/mt.fa.gz
mona add reads:SRR1039508 --out-dir fastq/public

# Register unpublished local FASTQs already in the project
mona add fastq/sample_R1.fastq.gz fastq/sample_R2.fastq.gz

# Fetch missing public files and record their sizes and SHA-256 digests in one pass
mona sync
```

### 2. Restore and verify in another environment

In the new environment, place `mona.toml`, `mona.lock`, and any `local` inputs at their project paths before restoring.

```sh
mona sync --locked
```

Each `present` or `restored` file matches the locked size and SHA-256 of the entire file. Run `mona check` for a later offline audit, after copying to another disk, or to verify the full lock after a partial sync.

To restore offline from a copy on shared storage, run `mona sync --locked --from /path/to/dir`.

### 3. Switch to published archives without changing pipeline paths

Once your private FASTQs are deposited in ENA or SRA, switch their sources with `mona replace --verify`.

```sh
mona replace --verify fastq/sample_R1.fastq.gz reads:SRR1039509@submitted --file SRR1039509_1.fastq.gz
mona replace --verify fastq/sample_R2.fastq.gz reads:SRR1039509@submitted --file SRR1039509_2.fastq.gz
```

Each command checks the published file's size and SHA-256 against the original `mona.lock` before updating its source in `mona.toml`. Your pipeline keeps the same `out` paths.

See [Getting started](https://k81ta.github.io/mona/getting-started/index.html) for a 5.4 KB end-to-end walkthrough and [Guides](https://k81ta.github.io/mona/guides/sequencing-reads.html) for full workflows.

## Repository

* 📋 **Reference & Releases:** [CLI reference](https://k81ta.github.io/mona/reference/cli.html) · [Project file schemas](https://k81ta.github.io/mona/reference/schemas.html) · [Changelog](https://k81ta.github.io/mona/project/changelog.html) · [GitHub releases](https://github.com/K81ta/mona/releases)
* 🤝 **Contributing:** [Report an issue](https://github.com/K81ta/mona/issues/new/choose) · [Contributing guide](https://github.com/K81ta/mona/blob/main/CONTRIBUTING.md)
