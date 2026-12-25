# mona

mona helps bioinformatics researchers acquire data, reuse what they already have, and share the exact inputs to an analysis. Use it for sequencing reads, reference genomes, annotations, study supplements, and unpublished files.

A download script records how you fetched data. mona also records **which bytes you used**, what each file represents, and where your analysis expects to find it. It can use a verified local copy, a private cache, or a shared lab pool before downloading again. Snakemake, Nextflow, and ordinary scripts can keep reading files at their usual paths.

Edit `mona.toml` (the **Intent**) as the study evolves. It describes the data you want, their placement, and any groups or relationships you specify. `mona sync` resolves that request and records the exact data in `inputs.mona.json` (the **Snapshot**). Share a Snapshot to let others restore and verify the pinned bytes. Share its Snapshot ID through a trusted channel if recipients need to confirm they received the intended definition. For unpublished inputs, arrange a separate trusted way for recipients to access those bytes.

## Install and try it

mona requires Python 3.11 or later. Install mona 0.8.0 with `pip install mona-biodata==0.8.0`, `uv tool install mona-biodata==0.8.0`, or `pixi add --pypi 'mona-biodata==0.8.0'` (or run `python -m pip install .` from a source checkout).

```sh
mona init
mona add 'https://hgdownload.soe.ucsc.edu/goldenPath/hg38/chromosomes/chrM.fa.gz'
mona sync --max-download-bytes 6000
```

These commands acquire the small UCSC hg38 mitochondrial FASTA and pin the compressed file. The [Quickstart](https://k81ta.github.io/mona/getting-started/index.html) shows how to preview the transfer, verify an expected digest, and restore into another directory using the cache.

## Use data from another project

```sh
mona restore paper.mona.json
mona verify paper.mona.json --offline
```

Start in an empty directory with the shared Snapshot. For a cold restore of large inputs, run `mona plan paper.mona.json --operation restore` first and choose a transfer budget. To reuse just part of the definition in your own project, use `mona import` with a Selection, Run, or individual input. Explore maintained definitions with `mona catalog list`.

- [Documentation](https://k81ta.github.io/mona/) explains installation, the research workflows, and shared storage.
- [CLI reference](https://k81ta.github.io/mona/reference/cli.html) lists commands, options, and machine-readable results.
- [Contributing](CONTRIBUTING.md) covers development and reporting issues. mona is distributed under the [MIT License](LICENSE).
