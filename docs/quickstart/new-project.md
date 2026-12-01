# Set up a new project

Record the human mitochondrial FASTA from Ensembl release 116 so someone else can restore it. [Install mona](install.md) if you are using it for the first time.

## Register the reference

Start in an empty project directory. The file pattern selects the mitochondrial chromosome and `--out` gives it a project-relative filename.

```sh
mkdir mt-project
cd mt-project
mona init
mona add reference --name mt --provider ensembl --species homo_sapiens \
  --release 116 --format fasta --file '*.dna.chromosome.MT.fa.gz' --out refs/mt.fa.gz
```

`mona add` writes the declaration to `mona.toml` and the selected archive member to `mona.lock`. To choose a different reference, [search by accession, species or release](../guides/reference-data.md).

## Download and check the FASTA

Ensembl supplies a BSD sum for this file. On the first download, `--pin` checks that sum and records the SHA-256 of the compressed bytes in the lock.

```sh
mona install --pin
mona install --check
gzip -dc refs/mt.fa.gz | head -n 1
```

The check reports `ok` for `refs/mt.fa.gz`. The header starts with `>MT`.

## Share the result

| File | What it contains | How the next checkout gets it |
| --- | --- | --- |
| `mona.toml` | Release, file selection and destination | Git |
| `mona.lock` | Selected archive member and its expected checksum | Git |
| `refs/mt.fa.gz` | The compressed FASTA used by the analysis | `mona install` |

In this new directory, initialize Git and commit the project files. Ignore the example's downloaded FASTA and mona's local working files.

```sh
git init
printf '%s\n' '/refs/mt.fa.gz' '/.mona/' '/.mona-project.lock' >> .gitignore
git add .gitignore mona.toml mona.lock
git commit -m "Pin the Ensembl release 116 mitochondrial FASTA"
```

For a project with several inputs, run `mona lock` and check that each `unpinned_files` value is zero before sharing. [Restore the committed project](restore.md)
