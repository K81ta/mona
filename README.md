# mona

mona is a command-line package manager for reference genomes, gene annotations, and sequencing reads. Declare the data you need in `mona.toml` and share it together with `mona.lock` so collaborators can install the same files.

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

Create a workspace and install mona v0.2.0 with the aria2 downloader.

```sh
pixi init mona-example
cd mona-example
pixi add 'python>=3.11' 'aria2>=1.35.0'
pixi add --pypi 'mona-biodata @ git+https://github.com/K81ta/mona.git@v0.2.0'
```

### Download your first reference

Register the human mitochondrial chromosome from Ensembl release 116. `add` checks the selection against the archive, writes `mona.toml` and `mona.lock`, and reports one file with 5,400 known download bytes.

```sh
pixi run mona init
pixi run mona add reference mt \
  --provider ensembl --species homo_sapiens --release 116 \
  --format fasta --file '*.dna.chromosome.MT.fa.gz' --extract
```

Download and extract the locked file, then check the FASTA header.

```sh
pixi run mona install
head -n 1 data/mt/Homo_sapiens.GRCh38.dna.chromosome.MT.fa
```

The header should read

```text
>MT dna:chromosome chromosome:GRCh38:MT:1:16569:1 REF
```

## Share or update the dataset

Commit `mona.toml` and `mona.lock` together. A collaborator or CI can run `mona install` in that directory. If the files disagree, installation stops before downloading. An edited file at a destination is preserved and mona reports the path.

After editing `mona.toml` by hand, run `mona lock` and review the diff. To check the archive again for an unchanged declaration, run `mona lock --refresh mt`. Files dropped from the lock remain on disk.
