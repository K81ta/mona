# Lock inputs for an analysis

Record a human mitochondrial FASTA at `refs/mt.fa.gz` so another checkout can restore it. [Install mona](install.md) and start in an empty project.

## Declare the reference

```sh
mkdir mt-analysis
cd mt-analysis
mona add reference --provider ensembl --species homo_sapiens \
  --release 116 --format fasta --file '*.dna.chromosome.MT.fa.gz' \
  --out refs/mt.fa.gz
```

`mona add` creates `mona.toml` if there is no project manifest. It queries Ensembl, expands the selected pattern to an exact member, and writes the member and its destination to the manifest. It downloads no FASTA bytes and writes no lock. To choose an exact member yourself, [copy a file from the search table](../guides/reference-data.md#ensembl-chromosome).

## Install and lock the compressed bytes

```sh
mona install
mona lock
mona check
```

Installation downloads the FASTA to `refs/mt.fa.gz` from the declared source. On the first install, mona reports that the file has no locked digest yet. Once the file is in place, `mona lock` measures the compressed file's size and SHA-256 and writes `mona.lock`. The offline check reports `ok` for the path. If you already have the file at the declared path, skip installation and run `mona lock` directly.

## Commit the files another checkout needs

```sh
git init
printf '%s\n' '/refs/mt.fa.gz' >> .gitignore
git add .gitignore mona.toml mona.lock
git commit -m "Lock the Ensembl release 116 mitochondrial FASTA"
```

Keep your analysis code in the same revision. To try the handoff, clone that revision into a second directory.

```sh
git clone . ../mt-checkout
cd ../mt-checkout
mona install
mona check
```

Both checkouts now have the same compressed bytes at `refs/mt.fa.gz`. [Compare the declaration with the locked file](../index.md#compare-the-declaration-with-the-lock)
