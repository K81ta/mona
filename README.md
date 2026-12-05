# mona

mona is a data package manager for bioinformatics projects. Declare public archive datasets, direct URL downloads, and unpublished local files in one `mona.toml`. Keep it and the matching `mona.lock` with your analysis code in Git. Another researcher can use a separate checkout to restore the same input bytes at the same project-relative paths. Supply unpublished files separately at their declared paths.

mona resolves remote files from metadata. It records the selected files, their paths, and any available expected digests before installation transfers the data. It verifies local inputs in place.

The [documentation](https://k81ta.github.io/mona/) describes the CLI and schema 3. The [product specification](https://github.com/K81ta/mona/blob/main/design/product-specification.md) records development plans.

[![Tests](https://github.com/K81ta/mona/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/K81ta/mona/actions/workflows/tests.yml?query=branch%3Amain)
[![Latest GitHub release](https://img.shields.io/github/v/release/K81ta/mona)](https://github.com/K81ta/mona/releases/latest)
[![Python 3.11 or later](https://img.shields.io/badge/python-3.11%2B-blue)](https://github.com/K81ta/mona/blob/main/pyproject.toml)
[![MIT license](https://img.shields.io/badge/license-MIT-green)](https://github.com/K81ta/mona/blob/main/LICENSE)

## How it works

Search RefSeq, GenBank, Ensembl, and GENCODE for references, or search for public sequencing reads. Use `mona add` to register a selection in both project files. If you edit the manifest by hand, use `mona lock` for added or removed inputs and `mona lock --refresh NAME` for edits to a previously locked input. Use `mona install --pin` to record any missing content digests on the first download.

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

Install [mona-biodata from PyPI](https://pypi.org/project/mona-biodata/) in a Python 3.11+ environment to get the `mona` command. Remote downloads also require aria2 1.35.0 or later. [Install with Pixi, uv, or pip](https://k81ta.github.io/mona/quickstart/install.html)

```sh
python -m pip install mona-biodata
mona --version
```

To restore an existing analysis, run these commands in the project directory containing its `mona.toml` and fully pinned `mona.lock`.

```sh
mona install
mona install --check
```

To register the mitochondrial FASTA shown above, start in a new project directory.

```sh
mona init
mona add reference --name mt --provider ensembl --species homo_sapiens \
  --release 116 --format fasta --file '*.dna.chromosome.MT.fa.gz' --out refs/mt.fa.gz
mona install --pin
```

## Documentation

- [Find a recipe by accession or file type](https://k81ta.github.io/mona/guides/recipes.html)
- [Set up a new project](https://k81ta.github.io/mona/quickstart/new-project.html)
- [Restore an existing project](https://k81ta.github.io/mona/quickstart/restore.html)
- [Find supported archives, accessions, and formats](https://k81ta.github.io/mona/reference/supported-data.html)
- [Look up commands and exit codes](https://k81ta.github.io/mona/reference/commands.html)
- [Read the manifest schema](https://k81ta.github.io/mona/reference/manifest.html) and [lockfile schema](https://k81ta.github.io/mona/reference/lockfile.html)
- [Read the changelog](https://k81ta.github.io/mona/project/changelog.html)
