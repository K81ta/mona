# mona: Declarative Data Lockfiles for Bioinformatics

[![Tests](https://github.com/K81ta/mona/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/K81ta/mona/actions/workflows/tests.yml?query=branch%3Amain)
[![Latest release](https://img.shields.io/github/v/release/K81ta/mona)](https://github.com/K81ta/mona/releases/latest)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)](https://github.com/K81ta/mona/blob/main/pyproject.toml)
[![MIT license](https://img.shields.io/badge/license-MIT-green)](https://github.com/K81ta/mona/blob/main/LICENSE)

📖 **[Documentation](https://k81ta.github.io/mona/)**

## Overview

`mona` is a command-line tool that pins bioinformatics input datasets to project-relative paths using two Git-tracked files: `mona.toml` declares where each file comes from and where it belongs, and `mona.lock` records its byte size and SHA-256 digest. Large sequence and reference files stay outside Git while Snakemake, Nextflow, and custom scripts read the exact same paths across environments—without hosting a data mirror or synchronizing a global cache.

## Highlights

- 📦 **Unified manifest for public and private data** — Declare ENA/SRA reads, GEO-linked runs, Ensembl/GENCODE/RefSeq references, direct URLs, and unpublished `local` files in a single `mona.toml`.
- 🔄 **Zero pipeline edits after publication** — Switch a FASTQ’s `source` from `local` to its archive entry while keeping `out` unchanged, and verify byte-for-byte identity against your original files.
- 🔒 **Offline byte-level verification** — Run `mona check` to verify file sizes and SHA-256 digests on disk without network access, including compressed `.gz` archives.
- 🧩 **Fits existing workflows** — Pair `mona.toml` and `mona.lock` with Git and Pixi or Conda so code, software, and input data are versioned in the same revision.

## Status

`mona` is in `v0.x` development. Releases may introduce backward-incompatible changes to CLI flags or project file schemas.

## Installation

Requires Python 3.11 or later.

| Environment | Command |
| --- | --- |
| Pixi workspace | `pixi add --pypi mona-biodata` |
| `uv` (user-wide CLI) | `uv tool install mona-biodata` |
| `pip` (active venv or Conda env) | `pip install mona-biodata` |

To install the latest development build from GitHub, run `uv tool install git+https://github.com/K81ta/mona.git`. See the [installation guide](https://k81ta.github.io/mona/getting-started/installation.html) for virtual environment setup.

## Usage

### 1. Declare and lock public and local inputs

Initialize a project, register public archives alongside unpublished local files at the paths your pipeline reads, fetch missing remote files, and lock their sizes and SHA-256 digests:

```sh
mona init

# Register a versioned reference and public sequencing reads
mona add reference --provider ensembl --species homo_sapiens --release 116 \
  --format fasta --file '*.dna.chromosome.MT.fa.gz' --out refs/mt.fa.gz
mona add reads SRR1039508 --out-dir fastq/public

# Register unpublished local FASTQs already in the project
mona add local fastq/sample_R1.fastq.gz fastq/sample_R2.fastq.gz

# Fetch public files and record measured sizes + SHA-256 in mona.lock
mona fetch
mona lock
```

### 2. Restore and verify in another environment

Commit `mona.toml` and `mona.lock` to Git. In a fresh checkout, place any private files at their recorded paths, restore public inputs, and verify everything offline:

```sh
mona restore
mona check
```

### 3. Switch to published archives without changing pipeline paths

Once private FASTQs are deposited to ENA or SRA, keep their `out` paths in `mona.toml` and update each `source` from `local` to `reads`:

```toml
[[input]]
out = "fastq/sample_R1.fastq.gz"
source = { kind = "reads", archive = "ena", run = "SRR1039509", distribution = "ena_fastq", member = "SRR1039509_1.fastq.gz" }

[[input]]
out = "fastq/sample_R2.fastq.gz"
source = { kind = "reads", archive = "ena", run = "SRR1039509", distribution = "ena_fastq", member = "SRR1039509_2.fastq.gz" }
```

With the original FASTQs in place, re-lock both paths and commit the updated `mona.toml` and `mona.lock` together:

```sh
mona lock fastq/sample_R1.fastq.gz fastq/sample_R2.fastq.gz
```

In a fresh checkout, `mona restore` verifies each downloaded FASTQ against the original file's size and SHA-256 digest before placing it at the same path your pipeline already uses.

## Repository

* 📋 **Reference & Releases:** [CLI reference](https://k81ta.github.io/mona/reference/cli.html) · [Project file schemas](https://k81ta.github.io/mona/reference/schemas.html) · [Changelog](https://k81ta.github.io/mona/project/changelog.html) · [GitHub releases](https://github.com/K81ta/mona/releases)
* 🤝 **Contributing:** [Report an issue](https://github.com/K81ta/mona/issues/new/choose) · [Contributing guide](https://github.com/K81ta/mona/blob/main/CONTRIBUTING.md)
