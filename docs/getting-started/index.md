# Getting started

Install `mona`, search a public archive catalog to find the exact file you need, lock a 5.4 KB human mitochondrial FASTA from Ensembl release 116, and restore the exact same bytes in another directory.

## 1. Install

Requires Python 3.11 or later. The PyPI package is `mona-biodata` and provides the `mona` CLI.

=== "Pixi"

    ```sh
    mkdir mt-project && cd mt-project
    pixi init
    pixi add --pypi mona-biodata
    pixi shell
    mona --version
    ```

=== "uv"

    ```sh
    uv tool install mona-biodata
    mona --version
    mkdir mt-project && cd mt-project
    ```

=== "pip"

    ```sh
    pip install mona-biodata
    mona --version
    mkdir mt-project && cd mt-project
    ```

=== "From GitHub"

    ```sh
    uv tool install git+https://github.com/K81ta/mona.git
    mona --version
    mkdir mt-project && cd mt-project
    ```

## 2. Search a catalog to find the exact file

When you do not know the exact filename or distribution layout yet, query the catalog with `mona search` (works anywhere without a project):

```sh
mona search ensembl:116/homo_sapiens --glob '*.fa.gz'
```

`mona search` prints a TSV table of available files. Pick the `source` and `file` values you want—here, the GRCh38 mitochondrial FASTA:

<div class="mona-tsv" role="region" aria-label="Selected Ensembl search row" tabindex="0" markdown="block">

```text
provider	species	taxon	assembly	release	annotation	format	file	source
ensembl	homo_sapiens	9606	GRCh38.p14	116	116	fasta	fasta/homo_sapiens/dna/Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz	ensembl:116/homo_sapiens/GRCh38.p14
```

</div>

## 3. Declare, fetch, and lock

Initialize the project, pass the `source` and `file` values from the search output to `mona add`, fetch the file, and record its size and SHA-256 digest in `mona.lock`:

```sh
mona init
mona add ensembl:116/homo_sapiens/GRCh38.p14 \
  --file 'fasta/homo_sapiens/dna/Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz' \
  --out refs/mt.fa.gz
mona sync
```

`mona add` writes the concrete recipe to `mona.toml` without downloading data. `mona sync` hashes the bytes as they download and records the results in `mona.lock`.

## 4. Restore and verify in another directory

Place only `mona.toml` and `mona.lock` in a clean directory, then restore and verify:

```sh
mkdir ../mt-restored && cp mona.toml mona.lock ../mt-restored/
mona --project ../mt-restored sync --locked refs/mt.fa.gz
mona --project ../mt-restored check
```

`mona sync --locked` requires `refs/mt.fa.gz` in both `mona.toml` and `mona.lock`, downloads it, and checks its size and SHA-256 digest before placing it on disk. `mona check` verifies every locked file offline:

<div class="mona-tsv" role="region" aria-label="mona check output" tabindex="0" markdown="block">

```text
out	status	sha256
refs/mt.fa.gz	ok	f446a3d571e05d3ded44bf1d6c630fdced5e584c6651cf31f62fd4e13cbd1574
```

</div>

## 5. Generated project files

```toml title="mona.toml"
version = 6

[[input]]
out = "refs/mt.fa.gz"
source = { kind = "reference", provider = "ensembl", release = "116", species = "homo_sapiens", assembly = "GRCh38.p14", member = "fasta/homo_sapiens/dna/Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz" }
```

```json title="mona.lock"
{
  "lock_version": 6,
  "files": {
    "refs/mt.fa.gz": {
      "size_bytes": 5400,
      "sha256": "f446a3d571e05d3ded44bf1d6c630fdced5e584c6651cf31f62fd4e13cbd1574"
    }
  }
}
```

## Next steps

- Understand the contract and command model in [How mona works](how-mona-works.md).
- Search and register [sequencing reads](../guides/sequencing-reads.md), [references and annotations](../guides/reference-data.md), or [local files and direct URLs](../guides/local-and-urls.md).
- See [Restoring and verifying](../guides/restoring-and-verifying.md) and [Updating and publishing](../guides/updating-and-publishing.md) for daily workflows.
