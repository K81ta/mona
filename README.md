# mona

mona is a data package manager for bioinformatics projects. Declare public archive files, direct downloads, and separately supplied local files in `mona.toml`. Commit it and `mona.lock` with your analysis code. In another checkout, mona restores the same bytes at the same project-relative paths, and `mona check` verifies them offline.

[![Tests](https://github.com/K81ta/mona/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/K81ta/mona/actions/workflows/tests.yml?query=branch%3Amain)
[![Latest GitHub release](https://img.shields.io/github/v/release/K81ta/mona)](https://github.com/K81ta/mona/releases/latest)
[![Python 3.11 or later](https://img.shields.io/badge/python-3.11%2B-blue)](https://github.com/K81ta/mona/blob/main/pyproject.toml)
[![MIT license](https://img.shields.io/badge/license-MIT-green)](https://github.com/K81ta/mona/blob/main/LICENSE)

## How it works

mona v0.5.0 uses project file format 4. The manifest starts with `version = 4`, and the lock contains `"lock_version": 4` at the top level.

- `mona add` writes one recipe per file to `mona.toml`. It expands archive selections to exact members without downloading dataset files. For a private input, declare its path and supply the file separately.
- `mona install` obtains missing remote files. For files already recorded in `mona.lock`, it verifies the size and SHA-256 before reusing or placing them.
- `mona lock` measures the files at their declared paths and records each source, byte size, and SHA-256. It hashes the bytes your analysis opens, including the compression wrapper of a `.gz` file.
- `mona check` compares files on disk with the lock, offline.

## Quickstart

These examples use the file-based format in the unreleased v0.5.0 checkout. Install from the repository with Python 3.11 or later to follow them. For a published package, use the documentation for that release. [Installation guide](docs/quickstart/install.md)

In a new analysis directory, register the human mitochondrial FASTA from Ensembl release 116, install it, and record the downloaded bytes.

```sh
mona add reference --provider ensembl --species homo_sapiens \
  --release 116 --format fasta --file '*.dna.chromosome.MT.fa.gz' \
  --out refs/mt.fa.gz
mona install
mona lock
mona check
```

Commit `mona.toml` and `mona.lock` with your analysis code. To reproduce an existing analysis, start in a checkout with both files, supply any private inputs at their declared paths, then run these commands.

```sh
mona install
mona check
```

## Documentation

- [Find a recipe by accession or file type](docs/guides/recipes.md)
- [Set up a new project](docs/quickstart/new-project.md)
- [Restore an existing project](docs/quickstart/restore.md)
- [Find supported archives, accessions, and formats](docs/reference/supported-data.md)
- [Look up commands and exit codes](docs/reference/commands.md)
- [Read the manifest schema](docs/reference/manifest.md) and [lockfile schema](docs/reference/lockfile.md)
- [Read the product specification](design/product-specification.md) and [published changelog](https://k81ta.github.io/mona/project/changelog.html)
