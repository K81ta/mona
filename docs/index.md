---
title: mona documentation
---

# mona documentation

mona is a command-line package manager for reference genomes, gene annotations, and sequencing reads. Declare the data you need in `mona.toml` and share `mona.lock` so collaborators can install the same files.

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

## Install with pip or uv

Use Python 3.11 or later and Git. Install aria2 separately and run `aria2c --version` to check for version 1.35.0 or later. For example, use `conda install -c conda-forge 'aria2>=1.35.0'` in an active Conda environment, `brew install aria2` on macOS, or `sudo apt install aria2` on Debian or Ubuntu.

To install with pip in a virtual environment on Linux or macOS, run the following commands with a supported Python interpreter.

```sh
python3 -m venv ~/.venvs/mona
. ~/.venvs/mona/bin/activate
python -m pip install --upgrade pip
python -m pip install 'git+https://github.com/K81ta/mona.git@main'
mona --help
```

To install with uv, run the following command.

```sh
uv tool install --python 3.15 'git+https://github.com/K81ta/mona.git@main'
```

The examples install from the `main` branch. To install a tagged release, use its tag in the Git URL, for example `@v0.1.0`.

If you are modifying mona, activate a virtual environment and run `python -m pip install -e .` from the repository root.

## Data sources

For reference assemblies and gene annotations, mona supports NCBI RefSeq, NCBI GenBank, Ensembl, and GENCODE. For sequencing reads, start with a run, experiment, study, BioProject, BioSample, or GEO accession. The command reference describes the available read formats.

- [Command reference](commands.md) — search archives, declare datasets, resolve versions, and install files.
- [Manifest and lockfile reference](manifest.md) — choose providers and accession types, select files with glob patterns, and read the locked file records.
