# mona

mona restores large input files at the paths your analysis already opens. In `mona.toml`, declare where to get each file and where it belongs. Record its source, byte size, and SHA-256 in `mona.lock`. Commit both files alongside your code and environment definition. Another researcher can clone the same Git revision, supply any private files, and run the original analysis with verified inputs.

[![Tests](https://github.com/K81ta/mona/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/K81ta/mona/actions/workflows/tests.yml?query=branch%3Amain)
[![Latest GitHub release](https://img.shields.io/github/v/release/K81ta/mona)](https://github.com/K81ta/mona/releases/latest)
[![Python 3.11 or later](https://img.shields.io/badge/python-3.11%2B-blue)](https://github.com/K81ta/mona/blob/main/pyproject.toml)
[![MIT license](https://img.shields.io/badge/license-MIT-green)](https://github.com/K81ta/mona/blob/main/LICENSE)

## Lock project inputs

This example records an Ensembl mitochondrial FASTA and the ENA FASTQs for public run `SRR1039508`. Allow about 2.47 GB per checkout for the compressed FASTQs. [Preview the files and sizes before installing](docs/guides/sequencing-reads.md#get-fastq-files-from-a-run)

With [mona installed](#install-mona), create an example Git repository and commit its input contract. In your own project, keep the analysis code and environment definition in the same revision.

```sh
mkdir analysis
cd analysis
git init
mona init
mona add reference --provider ensembl --species homo_sapiens \
  --release 116 --format fasta --file '*.dna.chromosome.MT.fa.gz' \
  --out refs/mt.fa.gz
mona add reads SRR1039508 --out-dir fastq
mona install
mona lock
printf '%s\n' '/refs/' '/fastq/' > .gitignore
git add .gitignore mona.toml mona.lock
git commit -m "Record reference and public reads"
```

## Restore in another checkout

From the `analysis` directory, clone the committed revision. Run `mona install` to restore the inputs and `mona check` to verify them offline.

```sh
git clone . ../analysis-copy
cd ../analysis-copy
mona install
mona check
```

## Install mona

Use Python 3.11 or later. The PyPI package is `mona-biodata` and the command is `mona`.

```sh
python -m pip install 'mona-biodata==0.5.0'
mona --version
```

[Installation guide](docs/quickstart/install.md)

## Documentation

- [Start a new project](docs/quickstart/new-project.md)
- [Reproduce a checkout](docs/quickstart/restore.md)
- [Understand the input contract](docs/concepts/input-contract.md) or [update a project's inputs](docs/guides/update-inputs.md)
- [Find supported archives, accessions, and formats](docs/reference/supported-data.md)
- [Look up commands and exit codes](docs/reference/commands.md) or [read the project file schemas](docs/reference/manifest.md)
- [Read the product specification](design/product-specification.md) or [browse the changelog](https://k81ta.github.io/mona/project/changelog.html)
