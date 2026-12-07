# Quickstart

Walk through initializing a project, locking a versioned Ensembl reference genome file, committing the project files to Git, and restoring the same file in a fresh checkout.

## 1. Initialize and declare an input

Create an empty manifest in your project directory and register the human mitochondrial FASTA from Ensembl release 116:

```sh
mkdir mt-project && cd mt-project
git init

mona init
mona add reference \
  --provider ensembl \
  --species homo_sapiens \
  --release 116 \
  --format fasta \
  --file '*.dna.chromosome.MT.fa.gz' \
  --out refs/mt.fa.gz
```

`mona add` queries the Ensembl catalog, resolves the exact member path, and writes a concrete `[[input]]` entry to `mona.toml` without downloading the FASTA yet.

## 2. Fetch, lock, and verify

Download the declared file, record its byte size and SHA-256 digest in `mona.lock`, and verify the file offline:

```sh
mona fetch
mona lock
mona check
```

`mona check` prints one row per locked file and exits `0` when every file matches:

<div class="mona-tsv" role="region" aria-label="mona check output" tabindex="0" markdown="block">

```text
out	status	sha256
refs/mt.fa.gz	ok	f446a3d571e05d3ded44bf1d6c630fdced5e584c6651cf31f62fd4e13cbd1574
```

</div>

## 3. Inspect the project files

`mona.toml` holds the acquisition recipe, and `mona.lock` pins the measured size (5,400 bytes) and SHA-256 digest for `refs/mt.fa.gz`:

=== "mona.toml"

    ```toml title="mona.toml"
    version = 5

    [[input]]
    out = "refs/mt.fa.gz"
    source = { kind = "reference", provider = "ensembl", release = "116", species = "homo_sapiens", assembly = "GRCh38", member = "fasta/homo_sapiens/dna/Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz" }
    ```

=== "mona.lock"

    ```json title="mona.lock"
    {
      "lock_version": 5,
      "files": {
        "refs/mt.fa.gz": {
          "source": {
            "kind": "reference",
            "provider": "ensembl",
            "release": "116",
            "species": "homo_sapiens",
            "assembly": "GRCh38",
            "member": "fasta/homo_sapiens/dna/Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz"
          },
          "size_bytes": 5400,
          "sha256": "f446a3d571e05d3ded44bf1d6c630fdced5e584c6651cf31f62fd4e13cbd1574"
        }
      }
    }
    ```

## 4. Commit the manifest and lockfile

Keep `refs/` out of Git and commit `mona.toml` and `mona.lock`:

```sh
echo "refs/" >> .gitignore
git add .gitignore mona.toml mona.lock
git commit -m "Lock Ensembl 116 MT reference"
```

## 5. Restore in a fresh checkout

In another clone or clean working tree without `refs/mt.fa.gz`, restore the locked input and verify it:

```sh
mona restore
mona check
```

`mona restore` confirms that `mona.toml` and `mona.lock` agree, downloads `refs/mt.fa.gz`, and verifies its size and SHA-256 digest before placing it on disk.

## Next steps

- Understand the contract between `mona.toml`, `mona.lock`, and your files in [How mona works](how-mona-works.md).
- Register [sequencing reads](../guides/sequencing-reads.md), [references and annotations](../guides/reference-data.md), or [local files and direct URLs](../guides/local-and-urls.md).
- Replace private `local` inputs with public archive entries in [Updating and publishing inputs](../guides/updating-and-publishing.md).
