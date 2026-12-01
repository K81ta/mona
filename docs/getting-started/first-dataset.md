# Your first dataset

Download the human mitochondrial chromosome from Ensembl release 116 and read its FASTA header. Start in a terminal with [mona and aria2 installed](install.md).

## Search for the sequence

Search the catalog from any directory. The `file` column reports the member path relative to the distribution.

```sh
mona search reference --provider ensembl --species homo_sapiens \
  --release 116 --format fasta --file '*.dna.chromosome.MT.fa.gz'
```

## Register the dataset

```sh
mkdir mona-example
cd mona-example
mona init
mona add reference --name mt --provider ensembl --species homo_sapiens \
  --release 116 --format fasta --file '*.dna.chromosome.MT.fa.gz' --out refs/mt.fa.gz
```

`mt` is the dataset name. `mona add` writes the declaration to `mona.toml` and records the selected file at `refs/mt.fa.gz` in `mona.lock`. It reads archive metadata without downloading the FASTA. If you later edit the `mt` declaration by hand, use `mona lock --refresh mt` to adopt the change.

## Install and verify the FASTA

This numbered Ensembl release provides a BSD sum for the FASTA. Use `--pin` to verify that metadata during the first download and record the SHA-256 of the source bytes.

```sh
mona install --pin
mona install --check --only mt
gzip -dc refs/mt.fa.gz | head -n 1
```

The offline check reports status `ok` for `refs/mt.fa.gz`. The FASTA header starts with `>MT`. mona keeps the archive bytes compressed. Decompress a separate copy downstream if a tool needs uncompressed FASTA.

## Share the result

Run `mona lock` to list every dataset and check that each `unpinned_files` value is zero. Commit `mona.toml` and the fully pinned `mona.lock` to Git alongside the analysis. Use plain `mona install` to restore the same bytes in another checkout or in CI. [Reproduce a dataset from a manifest and lock](../guides/reproduce-a-dataset.md)
