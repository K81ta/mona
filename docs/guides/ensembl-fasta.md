# Get a reference FASTA from Ensembl

Use the species, release, and sequence type your analysis needs. This example selects human chromosome 22 from release 116. With [mona installed](../getting-started/install.md), search from any directory.

```sh
mona search reference --provider ensembl --species homo_sapiens --release 116 \
  --format fasta --file '*.dna.chromosome.22.fa.gz'
```

Use the `assembly` column to match the reference build. The `file` column gives the distribution-relative path, which you can copy into `add reference --file`. Omit `--file` to list all FASTAs matching the other filters.

In your analysis directory, run `mona init` if you are starting a new project. Register and install the file.

```sh
mona add reference --name chr22 --provider ensembl --species homo_sapiens \
  --release 116 --format fasta --file '*.dna.chromosome.22.fa.gz' --out-dir refs/chr22
mona install --pin --only chr22
mona install --check --only chr22
```

The file is at `refs/chr22/fasta/homo_sapiens/dna/Homo_sapiens.GRCh38.dna.chromosome.22.fa.gz`. Using `--out-dir` retains the paths relative to the Ensembl release directory. For one exact destination filename, use `--out` instead.

Repeat `--file` with quoted patterns to select multiple files from one distribution. Each pattern must match at least one member. [File selection and placement](../manifest.md#reference-datasets)
