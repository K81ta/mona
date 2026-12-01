---
title: Home
hide:
  - navigation
  - toc
---

# Pin genomic datasets to your analysis

mona downloads reference genomes, gene annotations and sequencing reads from public archives. Commit `mona.toml` and `mona.lock` to reproduce the same files at the same project-relative paths.

## Install mona

Run in a new directory with Python 3.11+, Git and aria2 1.35+ installed. [Installation with Pixi, uv or pip](getting-started/install.md)

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install \
  git+https://github.com/K81ta/mona
```

## Download an Ensembl FASTA

Pin the human mitochondrial reference to Ensembl release 116 and install it from the lockfile.

```sh
mona init
mona add reference mt \
  --provider ensembl --release 116 \
  --species homo_sapiens \
  --format fasta --file \
  '*.dna.chromosome.MT.fa.gz'
mona lock
mona install
gzip -dc data/mt/*.fa.gz | head -n 1
```

The compressed FASTA is in `data/mt/`.
