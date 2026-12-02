# Pin inputs for an analysis

Record a human mitochondrial FASTA at `refs/mt.fa.gz` so another checkout can restore it. [Install mona v0.4.0](install.md) and start in an empty project.

## Declare the reference

```sh
mkdir mt-analysis
cd mt-analysis
mona init
mona add reference --name mt --provider ensembl --species homo_sapiens \
  --release 116 --format fasta --file '*.dna.chromosome.MT.fa.gz' \
  --out refs/mt.fa.gz
```

`mona init` creates `mona.toml`. The `add` command writes your glob and destination to the manifest, resolves metadata, and writes the selected member to the lock. Ensembl supplies a BSD sum for this file. The registration summary reports one unpinned file. To choose an exact member yourself, [copy a file from the search table](../guides/reference-data.md#ensembl-chromosome).

## Pin the compressed bytes

```sh
mona install --pin
mona install --check
mona lock
```

On the first download, mona checks the available size and BSD sum and records the SHA-256. Read the `ok` row from the offline check, then read the final lock summary.

<div class="mona-tsv" role="region" aria-label="Pinned dataset summary, tab separated" tabindex="0" markdown="block">

```text
name	runs	files	known_bytes	unknown_size_files	unpinned_files	destination
mt		1	5400	0	0	refs/mt.fa.gz
```

</div>

The empty `runs` field belongs to a reference. The zero in `unpinned_files` means the only file has a content digest. In a project with several inputs, check this column for every dataset.

## Commit the files another checkout needs

```sh
git init
printf '%s\n' '/refs/mt.fa.gz' '/.mona/' '/.mona-project.lock' >> .gitignore
git add .gitignore mona.toml mona.lock
git commit -m "Pin the Ensembl release 116 mitochondrial FASTA"
```

Keep your analysis code in the same revision. To try the handoff yourself, clone that revision into a second directory.

```sh
git clone . ../mt-checkout
cd ../mt-checkout
mona install
mona install --check
```

Both checkouts now have the same compressed bytes at `refs/mt.fa.gz`. [Compare the declaration with the pinned file](../index.md#compare-what-you-declare-with-what-you-pin)
