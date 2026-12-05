# mona: Reproducible Input Files for Bioinformatics Workflows

[![Tests](https://github.com/K81ta/mona/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/K81ta/mona/actions/workflows/tests.yml?query=branch%3Amain)
[![Latest release](https://img.shields.io/github/v/release/K81ta/mona)](https://github.com/K81ta/mona/releases/latest)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)](https://github.com/K81ta/mona/blob/main/pyproject.toml)
[![MIT license](https://img.shields.io/badge/license-MIT-green)](https://github.com/K81ta/mona/blob/main/LICENSE)

## Overview

Git pins your code and Pixi or Conda pins your software, but the reference release may live in a download script and the raw reads on a lab share. **mona** records each input’s source and project-relative path in `mona.toml` and its size and SHA-256 digest in `mona.lock`. Commit both files to reproduce the inputs your Snakemake rules, Nextflow processes, or scripts read on any machine, without hosting a data mirror or synchronizing a global cache.

## Highlights

- **One manifest for public and private inputs.** Declare ENA or SRA reads, runs linked from GEO, Ensembl or GENCODE releases, RefSeq assemblies, direct URLs, and unpublished `local` files together.
- **Keep pipeline paths after publication.** Switch each FASTQ’s `source` from `local` to its archive entry, retain its `out` path, and verify that the archive serves the original bytes.
- **Verify offline on the cluster.** Supply private files at their recorded paths and fetch public files from their archives. `mona check` verifies every locked input on disk, including compressed FASTQs.

## Status

mona is in v0.x development. Releases may introduce backward-incompatible changes to CLI flags or project file formats.

## Installation

Requires Python 3.11 or later.

| Method | Command |
| --- | --- |
| Pixi workspace | `pixi add --pypi mona-biodata` |
| uv (global CLI / one-off) | `uv tool install mona-biodata` / `uvx --from mona-biodata mona --version` |
| pip (active venv or Conda environment) | `pip install mona-biodata` |

To install from GitHub, run `uv tool install git+https://github.com/K81ta/mona.git`. For virtual environment setup, see the [installation guide](https://k81ta.github.io/mona/quickstart/install.html).

## Usage

### Lock and restore a public reference

Run this in an empty directory. It fetches the human mitochondrial FASTA from Ensembl release 116 (5.4 KB), records its digest, then restores the missing file and verifies it offline.

```sh
mona init
mona add reference --provider ensembl --species homo_sapiens --release 116 \
  --format fasta --file '*.dna.chromosome.MT.fa.gz' --out refs/mt.fa.gz
mona install
mona lock

rm refs/mt.fa.gz
mona install
mona check
```

### Track unpublished reads alongside the reference

If your raw FASTQs already exist at these paths, include them in the same lock.

```sh
mona add local fastq/sample_R1.fastq.gz fastq/sample_R2.fastq.gz
mona lock
```

To rerun the analysis elsewhere, follow the [guide to restoring public and private inputs](https://k81ta.github.io/mona/guides/local-and-urls.html#restore-a-public-reference-alongside-private-reads).

## Documentation & Repository

- **[Documentation site](https://k81ta.github.io/mona/)** · [Quickstart](https://k81ta.github.io/mona/quickstart/new-project.html) · [Switch to archived reads after publication](https://k81ta.github.io/mona/guides/sequencing-reads.html#keep-the-paths-your-analysis-already-uses) · [CLI reference](https://k81ta.github.io/mona/reference/commands.html) · [File schemas](https://k81ta.github.io/mona/reference/manifest.html)
- **Specifications & releases** · [Product specification](https://github.com/K81ta/mona/blob/main/design/product-specification.md) · [Changelog](https://k81ta.github.io/mona/project/changelog.html) · [GitHub releases](https://github.com/K81ta/mona/releases)
- **Contributing** · [Report an issue](https://github.com/K81ta/mona/issues/new/choose) · [Contributing guide](https://github.com/K81ta/mona/blob/main/CONTRIBUTING.md)
