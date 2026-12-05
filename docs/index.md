---
title: Home
hide:
  - navigation
  - toc
---

# Reproduce the inputs to your analysis

<div class="mona-intro" markdown="block">

Your analysis already knows which paths to open. Commit `mona.toml` and `mona.lock` with the code and its environment definition. In a fresh checkout, mona restores public inputs at those paths and verifies their sizes and SHA-256 digests. For private inputs, supply the files separately and mona checks them in place.

<p class="mona-actions" markdown="span">[Author an analysis](quickstart/new-project.md){ .md-button .md-button--primary } [Reproduce a checkout](quickstart/restore.md){ .md-button }</p>

</div>

## Author and reproduce a checkout

This demo records a human mitochondrial FASTA and the FASTQs distributed by ENA for public run `SRR1039508`. Allow about 2.47 GB per checkout for the compressed FASTQs. [Preview the reads and their sizes](guides/sequencing-reads.md#run-fastq)

### Author

With [mona installed](#install-mona), declare the files, install them, and record the bytes at their output paths. Ignore the data directories and commit the contract alongside your analysis.

```sh
mkdir author
cd author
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

### Reproduce the checkout { #restore-the-file-at-its-recorded-path }

From the author directory, clone into a separate directory and restore the inputs.

```sh
git clone . ../reader
cd ../reader
mona install
mona check
```

### Verify the input offline

`mona check` reports `ok` for a file when its size and SHA-256 match the lock. It needs no network access. [Read the statuses and exit codes](reference/commands.md#verify-offline)

## Install mona

Use Python 3.11 or later. Install the PyPI package and invoke the `mona` command.

```sh
python -m pip install 'mona-biodata==0.5.0'
mona --version
```

[Installation guide](quickstart/install.md)

## Choose what to do next { #choose-your-next-input }

[Work on an existing project](guides/update-inputs.md) or [find supported archives, accessions, and formats](reference/supported-data.md).

## Compare the declaration with the lock

The manifest gives each file an `out` and a `source`. The lock records that source and the measured size and SHA-256 of the bytes at `out`. [Understand the input contract](concepts/input-contract.md) · [Compare the complete project files](reference/manifest.md#mt-record)
