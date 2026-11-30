# mona

Declare. Lock. Reproduce.

A package manager for reproducible biological datasets. Declare reference genomes, annotations, and sequencing reads in `mona.toml` and commit the generated `mona.lock` alongside your analysis.

[![Tests](https://github.com/K81ta/mona/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/K81ta/mona/actions/workflows/tests.yml?query=branch%3Amain)
[![Latest GitHub release](https://img.shields.io/github/v/release/K81ta/mona)](https://github.com/K81ta/mona/releases/latest)
[![Python 3.11 or later](https://img.shields.io/badge/python-3.11%2B-blue)](pyproject.toml)
[![MIT license](https://img.shields.io/badge/license-MIT-green)](LICENSE)

[Quickstart](#quickstart) · [Installation](#installation) · [Data sources](#data-sources)

## Why mona?

An archive accession can point to several files, and a study can gain new sequencing runs over time. The lock records the selected files, their destinations, and the checksums or sizes used to verify them, so collaborators can install the same inputs.

```mermaid
flowchart LR
    manifest["mona.toml"] -->|mona lock| lock["mona.lock"]
    lock -->|mona install --locked| data["data/"]
```

## Quickstart

The human mitochondrial chromosome from Ensembl release 116 is a 5,400-byte compressed FASTA. To try a complete download, save the following as `mona.toml` in a new analysis project.

```toml
version = 1
directory = "data"

[reference.human_mt]
provider = "ensembl"
release = "116"
species = "homo_sapiens"
format = "fasta"
file = "Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz"
extract = true
```

Run these commands from the directory containing the manifest. With Pixi, first enter `pixi shell`, or prefix each mona command with `pixi run`.

```sh
mona lock
mona install --locked
head -n 1 data/human_mt/Homo_sapiens.GRCh38.dna.chromosome.MT.fa
```

The installed FASTA starts with this header.

```text
>MT dna:chromosome chromosome:GRCh38:MT:1:16569:1 REF
```

`human_mt` names the package and its directory under `data/`. With `extract = true`, mona verifies the archive and writes the decompressed file without its `.gz` or `.bgz` suffix.

## Data sources

| Source | Data | Identifiers or examples |
| --- | --- | --- |
| NCBI RefSeq (`ncbi_refseq`) | Reference assemblies and annotations | `assembly = "GCF_000001405.40"`. Use the `annotation` filter for a specific annotation release. |
| NCBI GenBank (`ncbi_genbank`) | Submitted assemblies | `assembly = "GCA_000001405.29"`. |
| Ensembl (`ensembl`) | Reference sequences and annotations | `species = "homo_sapiens"`, `release = "116"`. Calendar releases also support the `assembly` filter. |
| GENCODE (`gencode`) | Human and mouse gene annotations | `species = "human"`, `release = "46"`. |
| ENA, SRA, DDBJ | Sequencing reads | Runs (`SRR`, `ERR`, `DRR`), experiments (`SRX`, `ERX`, `DRX`), studies (`SRP`, `ERP`, `DRP`). |
| BioProject, BioSample | Reads associated with a project or sample | BioProject (`PRJNA`, `PRJEB`, `PRJDB`), BioSample (`SAMN`, `SAMEA`, `SAMD`). |
| GEO | Sequencing runs associated with a series or sample | Series (`GSE`), samples (`GSM`). |

Use `mona search reference` with filters such as `--provider`, `--release`, `--assembly`, and `--file` to list matching files and URLs. `mona search reads` takes an accession and reports the file count and byte total per run and format. Available read formats are `ena_fastq`, `submitted`, and `sra`. Both searches print tab-separated results.

## Installation

### Pixi

In your analysis directory, run `pixi init` if you are creating a new Pixi workspace. Then install Python, the aria2 downloader, and mona in the workspace. The Git dependency uses the Python distribution name `mona-biodata`, which provides the `mona` command.

```sh
pixi add 'python>=3.11' 'aria2>=1.35.0'
pixi add --pypi 'mona-biodata @ git+https://github.com/K81ta/mona.git@main'
pixi run mona --help
```

These commands install the development version from `main`. To install the v0.1.0 release, replace `@main` with `@v0.1.0` in the Git URL. The same choice applies to pip and uv below.

### pip or uv

Use Python 3.11 or later and Git. Install aria2 1.35.0 or later separately and check that `aria2c --version` works. You can install it with `conda install -c conda-forge 'aria2>=1.35.0'` in an active Conda environment, `brew install aria2` on macOS, or `sudo apt install aria2` on Debian or Ubuntu.

With pip, create a virtual environment and install from GitHub. This example uses Python 3.15.

```sh
python3.15 -m venv ~/.venvs/mona
. ~/.venvs/mona/bin/activate
python -m pip install --upgrade pip
python -m pip install 'git+https://github.com/K81ta/mona.git@main'
mona --help
```

With uv, run `uv tool install --python 3.15 'git+https://github.com/K81ta/mona.git@main'`. For an editable install, clone the repository and run `python -m pip install -e .` from its root with a virtual environment active.

## Manage a project

- **Create a manifest.** `mona init` creates `mona.toml` with the default destination `data/`. Use `mona init --directory datasets` to choose another destination.
- **Add a declaration.** Edit the manifest and run `mona lock`, or use `mona add reference` or `mona add reads` with a new package name to record and resolve it in one step. For reads, supply the accession and `--format`. Use `--extract` for gzip extraction.
- **Select reference files.** Each declaration must resolve to one distribution. `--file` must match exactly one file. With `--files`, every pattern must match at least one file and mona selects their union. Omit both if the other filters identify exactly one file. Patterns are case-sensitive and relative to the distribution directory. Quote them in the shell.
- **Control updates.** `mona lock` reuses unchanged declarations, including their run lists. To discover updates for a single package, use `mona lock --refresh` followed by its name and review the lockfile diff.
- **Install.** `mona install` updates the lock as needed. `mona install --locked` requires the manifest and lock to agree. `mona install --frozen` uses the lock alone. Select packages with `--only` and comma-separated names, or change the default of four simultaneous downloads with `--jobs`.

On first install, mona reuses an untracked destination only when it contains the original, unexpanded file and matches the locked checksum. If verification fails, only a size is available, or the destination is for extracted content, installation stops and preserves the existing file. Move the file aside before retrying.

Search and lock accept `--offline` to use cached metadata. Search accepts `--refresh` to fetch current metadata. Set `MONA_CACHE_DIR` to override the default cache at `~/.cache/mona`. Installation downloads missing data files separately. Set `NCBI_API_KEY` to use an API key for HTTPS requests to NCBI Datasets and Entrez E-utilities.
