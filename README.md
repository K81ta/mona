# mona

mona is a command-line package manager for bioinformatics datasets. Use it to restore the exact reference genomes, gene annotations, and sequencing reads your analysis uses. Find references in RefSeq, GenBank, Ensembl, and GENCODE, follow GEO records to public sequencing runs, and select ENA FASTQ, original submitted files, or normalized SRA. You can also declare direct downloads and local inputs.

During initial development (v0.x), mona does not guarantee backward compatibility across releases.

[![Tests](https://github.com/K81ta/mona/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/K81ta/mona/actions/workflows/tests.yml?query=branch%3Amain)
[![Latest GitHub release](https://img.shields.io/github/v/release/K81ta/mona)](https://github.com/K81ta/mona/releases/latest)
[![Python 3.11 or later](https://img.shields.io/badge/python-3.11%2B-blue)](pyproject.toml)
[![MIT license](https://img.shields.io/badge/license-MIT-green)](LICENSE)

## How it works

**Search → add → lock → install.** Search archive catalogs, then use `mona add` to register a selection in `mona.toml` and `mona.lock`. If you edit the manifest by hand, run `mona lock` to update the file selection. Both commands use metadata for remote files. Only `mona install` transfers the data. Use `mona install --pin` to record any missing content digests on the first download.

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
- [Read the changelog](https://k81ta.github.io/mona/project/changelog.html)
