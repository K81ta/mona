---
layout: default
title: mona documentation
---

# mona documentation

For a first download, follow the Pixi Quickstart in the project README. It installs mona and downloads the human mitochondrial chromosome from Ensembl. [Start the Quickstart](https://github.com/K81ta/mona#quickstart)

- [Command reference](commands.md) — search archives, declare datasets, resolve versions, and install files.
- [Manifest and lockfile reference](manifest.md) — choose providers and accession types, select files with glob patterns, and read the locked file records.

## Data sources

For reference assemblies and gene annotations, mona supports NCBI RefSeq, NCBI GenBank, Ensembl, and GENCODE. For sequencing reads, start with a run, experiment, study, BioProject, BioSample, or GEO accession. The command reference describes the available read formats.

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
