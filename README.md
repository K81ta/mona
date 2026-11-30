# mona

mona is a command-line package manager for reference genomes, gene annotations, and sequencing reads. Declare the data you need in `mona.toml` and share it together with `mona.lock` so collaborators can install the same files.

[![Tests](https://github.com/K81ta/mona/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/K81ta/mona/actions/workflows/tests.yml?query=branch%3Amain)
[![Latest GitHub release](https://img.shields.io/github/v/release/K81ta/mona)](https://github.com/K81ta/mona/releases/latest)
[![Python 3.11 or later](https://img.shields.io/badge/python-3.11%2B-blue)](pyproject.toml)
[![MIT license](https://img.shields.io/badge/license-MIT-green)](LICENSE)

## Quickstart

### Install mona with Pixi

Install Git first. If you need Pixi on Linux or macOS, run the installer below and reopen your terminal. [Pixi installation instructions](https://pixi.sh/latest/installation/)

```sh
curl -fsSL https://pixi.sh/install.sh | sh
```

Create a workspace and install mona and its downloader.

```sh
pixi init mona-example
cd mona-example
pixi add 'python>=3.11' 'aria2>=1.35.0'
pixi add --pypi 'mona-biodata @ git+https://github.com/K81ta/mona.git@main'
```

### Download your first reference

In the same workspace, download the human mitochondrial chromosome from Ensembl release 116.

```sh
pixi run mona init
pixi run mona add reference mt \
  --provider ensembl --species homo_sapiens --release 116 \
  --format fasta --file '*.dna.chromosome.MT.fa.gz' --extract
pixi run mona install
```

The extracted FASTA is at `data/mt/Homo_sapiens.GRCh38.dna.chromosome.MT.fa`.

`mona add` resolves the selection and reports its file count and known download size. After manual edits to `mona.toml`, run `mona lock`. Collaborators and CI can then run `mona install` with the matching manifest and lock.
