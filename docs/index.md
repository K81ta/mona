---
title: Home
hide:
  - navigation
  - toc
---

# Reproduce the inputs to your analysis

<div class="mona-intro" markdown="block">

Use mona, a bioinformatics data package manager, to declare the references, sequencing reads, direct downloads, and private files your analysis uses. Commit `mona.toml` and `mona.lock` with your code. In another checkout, restore the same bytes at the same paths and verify them offline.

<p class="mona-actions" markdown="span">[Lock inputs for an analysis](quickstart/new-project.md){ .md-button .md-button--primary } [Restore a checkout](quickstart/restore.md){ .md-button }</p>

<nav class="mona-shortcuts" aria-label="Input recipes" markdown="block">

- [Get a genome from a `GCF_` accession](guides/reference-data.md#ncbi-genome)
- [Get FASTQs from an `SRR` accession](guides/sequencing-reads.md#run-fastq)
- [Register local R1/R2 FASTQs](guides/local-and-urls.md#local-fastq)

</nav>

</div>

## Install mona

These examples document project file format 4 in the unreleased v0.5.0 checkout. Use Python 3.11 or later and install from that checkout. [Set up mona with Pixi, uv, or pip](quickstart/install.md)

## Compare the declaration with the lock

The manifest names the exact human mitochondrial FASTA from Ensembl release 116. The path in `out` is the filename your analysis opens.

<div class="mona-pair" markdown="block">
<div class="mona-panel" markdown="block">

`mona.toml` · Declare the input

```toml
version = 4

[[input]]
out = "refs/mt.fa.gz"

[input.source]
kind = "reference"
provider = "ensembl"
distribution = "numbered:116:homo_sapiens:GRCh38"
assembly = "GRCh38"
release = "116"
annotation = "116"
species = "homo_sapiens"
taxon = 9606
member = "fasta/homo_sapiens/dna/Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz"
url = "https://ftp.ensembl.org/pub/release-116/fasta/homo_sapiens/dna/Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz"
```

</div>
<div class="mona-panel mona-record" markdown="block">

`mona.lock` · Record the bytes

Excerpt from the `files["refs/mt.fa.gz"]` record. The record also contains the declared `source`. The full lock includes the top-level `"lock_version": 4` field. [Read the complete lock](reference/lockfile.md#mt-record)

```json
{
  "size_bytes": 5400,
  "sha256": "f446a3d571e05d3ded44bf1d6c630fdced5e584c6651cf31f62fd4e13cbd1574"
}
```

</div>
</div>

`mona install` downloads the declared member. `mona lock` measures the compressed bytes at the destination. Commit both project files with your analysis. [Follow the mitochondrial FASTA recipe](quickstart/new-project.md)

## Restore the file at its recorded path

Start in a checkout containing the committed pair, or [create the mitochondrial example](quickstart/restore.md#get-example). Run `mona install`. Git supplies the project files and mona downloads the FASTA.

<div class="mona-pair" markdown="block">
<div class="mona-panel" markdown="block">

Before `mona install`

```text
analysis/
├── mona.toml
└── mona.lock
```

</div>
<div class="mona-panel" markdown="block">

After `mona install`

```text
analysis/
├── mona.toml
├── mona.lock
└── refs/
    └── mt.fa.gz
```

</div>
</div>

## Verify the input offline

```sh
mona check
```

<div class="mona-tsv" role="region" aria-label="Offline verification output, tab separated" tabindex="0" markdown="block">

```text
out	status	sha256
refs/mt.fa.gz	ok	f446a3d571e05d3ded44bf1d6c630fdced5e584c6651cf31f62fd4e13cbd1574
```

</div>

An `ok` row means the bytes match the locked digest. Read the FASTA header with `gzip -dc refs/mt.fa.gz | head -n 1`. It begins with `>MT`. [Read file statuses and exit codes](reference/commands.md#verify-offline)

## Choose your next input

[Find a recipe by accession or file type](guides/recipes.md) · [Find supported archives, accessions, and formats](reference/supported-data.md)
