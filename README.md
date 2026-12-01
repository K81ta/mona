# mona

mona is a data package manager for bioinformatics projects. Declare public archive datasets, direct URL downloads, and unpublished local files in one `mona.toml`. Keep it and the matching `mona.lock` with your analysis code in Git. Another researcher can use a separate checkout to restore the same input bytes at the same project-relative paths. Supply unpublished files separately at their declared paths.

mona resolves remote files from metadata. It records the selected files, their paths, and any available expected digests before installation transfers the data. It verifies local inputs in place. External services and tools handle data hosting and backups, decompression, format conversion, indexing, parsing and joining supplementary tables, generating pipeline-specific sample sheets, and running analyses.

During initial development (v0.x), mona does not guarantee backward compatibility across releases. The [product specification](docs/project/product-specification.md) describes the compatibility contract planned for v1.x.

[![Tests](https://github.com/K81ta/mona/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/K81ta/mona/actions/workflows/tests.yml?query=branch%3Amain)
[![Latest GitHub release](https://img.shields.io/github/v/release/K81ta/mona)](https://github.com/K81ta/mona/releases/latest)
[![Python 3.11 or later](https://img.shields.io/badge/python-3.11%2B-blue)](pyproject.toml)
[![MIT license](https://img.shields.io/badge/license-MIT-green)](LICENSE)

## How it works

**Search → add → lock → install.** Search RefSeq, GenBank, Ensembl, and GENCODE for references, or search for public sequencing reads. Use `mona add` to register a selection in both project files. If you edit the manifest by hand, use `mona lock` for added or removed inputs and `mona lock --refresh NAME` for edits to a previously locked input. Use `mona install --pin` to record any missing content digests on the first download.

This declaration selects the human mitochondrial FASTA from Ensembl release 116.

```toml
version = 3

[reference.mt]
provider = "ensembl"
species = "homo_sapiens"
release = "116"
format = "fasta"
files = ["*.dna.chromosome.MT.fa.gz"]
out = "refs/mt.fa.gz"
```

Commit `mona.toml` and the fully pinned `mona.lock` to Git. Run `mona install` from a checkout or in CI to restore the same bytes at the same project-relative paths.

## Quickstart

With Python 3.11+, Git, and aria2 1.35+ installed, install mona from GitHub in your Python environment. [Install with Pixi, uv, or pip](https://k81ta.github.io/mona/getting-started/install.html)

```sh
python -m pip install 'git+https://github.com/K81ta/mona.git@main'
```

In a new project directory, run the following commands to install the FASTA declared above.

```sh
mona init
mona add reference --name mt --provider ensembl --species homo_sapiens \
  --release 116 --format fasta --file '*.dna.chromosome.MT.fa.gz' --out refs/mt.fa.gz
mona install --pin
```

## Documentation

- [Pin your first dataset](https://k81ta.github.io/mona/getting-started/first-dataset.html)
- [Reproduce a dataset from a manifest and lock](https://k81ta.github.io/mona/guides/reproduce-a-dataset.html)
- [Find supported archives, accessions, and formats](https://k81ta.github.io/mona/reference/supported-data.html)
- [Look up commands and exit codes](https://k81ta.github.io/mona/commands.html)
- [Read the manifest schema](docs/manifest.md) and [lockfile schema](docs/reference/lockfile.md)
- [Read the changelog](https://k81ta.github.io/mona/project/changelog.html)
