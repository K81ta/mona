# mona

mona is a command-line package manager for reference genomes, gene annotations, and sequencing reads. Select datasets in `mona.toml` and record the selected files in `mona.lock`.

[![Tests](https://github.com/K81ta/mona/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/K81ta/mona/actions/workflows/tests.yml?query=branch%3Amain)
[![Latest GitHub release](https://img.shields.io/github/v/release/K81ta/mona)](https://github.com/K81ta/mona/releases/latest)
[![Python 3.11 or later](https://img.shields.io/badge/python-3.11%2B-blue)](pyproject.toml)
[![MIT license](https://img.shields.io/badge/license-MIT-green)](LICENSE)

[Documentation](https://k81ta.github.io/mona/) · [Command reference](https://k81ta.github.io/mona/commands.html) · [Changelog](https://k81ta.github.io/mona/project/changelog.html)

## Quickstart

### Install mona with Pixi

Install Git first. If you need Pixi on Linux or macOS, run the installer below and reopen your terminal. [Pixi installation instructions](https://pixi.sh/latest/installation/)

```sh
curl -fsSL https://pixi.sh/install.sh | sh
```

Create a workspace and install mona from main with the aria2 downloader.

```sh
pixi init mona-example
cd mona-example
pixi add 'python>=3.11' 'aria2>=1.35.0'
pixi add --pypi 'mona-biodata @ git+https://github.com/K81ta/mona.git@main'
```

### Download your first reference

Declare the human mitochondrial chromosome from Ensembl release 116 in `mona.toml`.

```sh
pixi run mona init
pixi run mona add reference mt \
  --provider ensembl --species homo_sapiens --release 116 \
  --format fasta --file '*.dna.chromosome.MT.fa.gz'
```

Lock the archive bytes, verify the installation, and read the compressed FASTA header. For this numbered Ensembl release, locking downloads the file to compute its SHA-256.

```sh
pixi run mona lock
pixi run mona install
gzip -dc data/mt/Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz | head -n 1
```

The example produces this FASTA header.

```text
>MT dna:chromosome chromosome:GRCh38:MT:1:16569:1 REF
```

## Share or update the dataset

To share the dataset definition, commit `mona.toml` and `mona.lock` alongside the analysis code. On another machine or in CI, check out that revision and run `mona install` in the directory containing both files. If the files disagree, installation stops before downloading. An edited file at a destination is preserved and mona reports the path.

After editing `mona.toml` by hand, run `mona lock` and review the diff. To check the archive again for an unchanged declaration, run `mona lock --refresh mt`. Files dropped from the lock remain on disk.

Projects created with v0.2.0 use schema v1. Run `mona migrate` to preserve their selected archives and produce a v2 lock. Review any compressed output paths reported by the command. [Migration and lock behavior](docs/commands.md#migrate-a-v1-project)
