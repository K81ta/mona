---
title: Home
hide:
  - navigation
  - toc
---

# Reproduce the inputs to your analysis

<div class="mona-intro" markdown="block">

Use mona, a bioinformatics data package manager, to declare the references, sequencing reads, direct downloads, and private files your analysis uses. Commit `mona.toml` and `mona.lock` with your code. In another checkout, restore the same bytes at the same paths and verify them offline.

<p class="mona-actions" markdown="span">[Pin inputs for an analysis](quickstart/new-project.md){ .md-button .md-button--primary } [Restore a checkout](quickstart/restore.md){ .md-button }</p>

<nav class="mona-shortcuts" aria-label="Input recipes" markdown="block">

- [Get a genome from a `GCF_` accession](guides/reference-data.md#ncbi-genome)
- [Get FASTQs from an `SRR` accession](guides/sequencing-reads.md#run-fastq)
- [Register local R1/R2 FASTQs](guides/local-and-urls.md#local-fastq)

</nav>

</div>

## Install mona

Install v0.4.1 on Linux or macOS with Git, Python 3.11 or later, and aria2 1.35.0 or later for remote transfers. [Set up the tools in a fresh environment](quickstart/install.md)

=== "Pixi"

    In a Pixi workspace, install the tools and open its shell.

    ```sh
    pixi add 'python>=3.11' 'aria2>=1.35.0'
    pixi add --pypi 'mona-biodata @ git+https://github.com/K81ta/mona.git@v0.4.1'
    pixi shell
    ```

=== "uv"

    With aria2 on your path, install the command-line tool.

    ```sh
    uv tool install --python 3.11 'git+https://github.com/K81ta/mona.git@v0.4.1'
    ```

=== "pip"

    In an activated Python environment with aria2 on your path, run this command.

    ```sh
    python -m pip install 'git+https://github.com/K81ta/mona.git@v0.4.1'
    ```

## Compare what you declare with what you pin

Select the human mitochondrial FASTA from Ensembl release 116. The pattern in `files` matches an archive member. Set `out` to the filename your analysis will open.

<div class="mona-pair" markdown="block">
<div class="mona-panel" markdown="block">

`mona.toml` · Declare the input

```toml
version = 3

[reference.mt]
provider = "ensembl"
species = "homo_sapiens"
release = "116"
format = "fasta"
files = ["*.dna.chromosome.MT.fa.gz"]
out = "refs/mt.fa.gz"
```

</div>
<div class="mona-panel mona-record" markdown="block">

`mona.lock` · Read the pinned file

Fields from `datasets.mt.files[0]` after `mona install --pin`

```json
{
  "member": "fasta/homo_sapiens/dna/Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz",
  "path": "refs/mt.fa.gz",
  "size_bytes": 5400,
  "checksum": "sha256:f446a3d571e05d3ded44bf1d6c630fdced5e584c6651cf31f62fd4e13cbd1574",
  "checksum_source": "first-acquisition"
}
```

</div>
</div>

The reference resolves to GRCh38. Ensembl publishes a BSD sum for this member. On the first download, `mona install --pin` checks the available metadata and records SHA-256 for the compressed bytes. Commit the resulting lock with the manifest. [Open the full manifest and lock from v0.4.0](https://github.com/K81ta/mona/tree/v0.4.0/examples/mt)

## Restore the file at its recorded path

Start in a checkout containing the committed pair, or [get the tagged example files](quickstart/restore.md#get-example). Run `mona install`. Git supplies the project files and mona downloads the FASTA.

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
mona install --check
```

<div class="mona-tsv" role="region" aria-label="Offline verification output, tab separated" tabindex="0" markdown="block">

```text
name	path	status	checksum
mt	refs/mt.fa.gz	ok	sha256:f446a3d571e05d3ded44bf1d6c630fdced5e584c6651cf31f62fd4e13cbd1574
```

</div>

An `ok` row means the bytes match the locked digest. Read the FASTA header with `gzip -dc refs/mt.fa.gz | head -n 1`. It begins with `>MT`. [Read file statuses and exit codes](reference/commands.md#verify-offline)

## Choose your next input

[Find a recipe by accession or file type](guides/recipes.md) · [Find supported archives, accessions, and formats](reference/supported-data.md)
