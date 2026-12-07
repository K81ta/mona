---
title: Home
hide:
  - navigation
  - toc
---

# Restore the exact files your analysis opens

<div class="mona-intro" markdown="block">

Keep large bioinformatics inputs outside Git and commit their sources, sizes, and SHA-256 digests alongside your code and environment definition. In a fresh checkout, `mona` restores each file to the exact project-relative path your pipeline expects.

=== "Pixi"

    ```sh
    pixi add --pypi mona-biodata
    ```

=== "uv"

    ```sh
    uv tool install mona-biodata
    ```

=== "pip"

    ```sh
    pip install mona-biodata
    ```

<p class="mona-actions" markdown="span">[Get started](getting-started/quickstart.md){ .md-button .md-button--primary } [Installation](getting-started/installation.md){ .md-button } [GitHub](https://github.com/K81ta/mona){ .md-button }</p>

</div>

## Lock and restore inputs

Declare public references or sequencing reads in `mona.toml`, fetch them into the project, and record their measured sizes and SHA-256 digests in `mona.lock`:

```sh
mona init
mona add reference --provider ensembl --species homo_sapiens --release 116 \
  --format fasta --file '*.dna.chromosome.MT.fa.gz' --out refs/mt.fa.gz
mona add reads SRR1039508 --out-dir fastq
mona fetch
mona lock
git add mona.toml mona.lock && git commit -m "Lock project inputs"
```

In a fresh checkout of that commit, restore every declared file and verify its integrity offline:

```sh
mona restore
mona check
```

## Features

<div class="grid cards mona-features" markdown="1">

- **Keep analysis paths fixed**

    Switch a FASTQ's `source` from `local` to a published ENA or SRA entry while keeping its `out` path unchanged across your pipeline scripts.

- **Two Git-tracked files**

    Commit `mona.toml` (where files come from) and `mona.lock` (measured byte sizes and SHA-256 digests) without storing raw sequence data in Git.

- **Offline integrity checks**

    Run `mona check` to verify every locked file on disk against its recorded size and SHA-256 digest without network access.

- **Built for scientific workflows**

    Pair `mona.toml` and `mona.lock` with Git, Pixi or Conda, and Snakemake or Nextflow so code, software, and data travel in the same revision.

</div>

## Next steps

- **New to mona?** — Follow the [Quickstart](getting-started/quickstart.md) to lock and restore your first input, or read [How mona works](getting-started/how-mona-works.md).
- **Registering inputs** — Declare [sequencing reads](guides/sequencing-reads.md), [references and annotations](guides/reference-data.md), or [local files and direct URLs](guides/local-and-urls.md).
- **Switching to published archives** — Replace private `local` inputs with public archive entries in [Updating and publishing inputs](guides/updating-and-publishing.md).
- **Restoring a received analysis** — Rebuild and verify a project checkout in [Restoring and verifying checkouts](guides/restoring-and-verifying.md).
