# Local files and direct URLs

Declare separately supplied files with `local` and single files at shareable HTTP, HTTPS, or FTP links with `url`.

## Register local files

Place your private files at the project-relative paths your analysis opens, then register and lock them:

```sh
mona add local inputs/sample_R1.fastq.gz inputs/sample_R2.fastq.gz
mona lock
```

Commit `mona.toml` and `mona.lock` to Git and keep the FASTQ files out of version control. In another environment, copy the byte-identical files to `inputs/sample_R1.fastq.gz` and `inputs/sample_R2.fastq.gz` before running `mona restore` or `mona check`.

## Mix local files with public inputs

Register public inputs in the same project alongside your local files:

```sh
mona add reference --provider ensembl --species homo_sapiens \
  --release 116 --format fasta --file '*.dna.chromosome.MT.fa.gz' \
  --out refs/mt.fa.gz
mona fetch
mona lock
```

`mona fetch` reports the existing local FASTQs as present and downloads `refs/mt.fa.gz`, and `mona lock` records all three files together.

In a fresh checkout, supply the local FASTQs first, then restore and verify the full project:

```sh
mkdir -p inputs
cp /shared/read-pair/sample_R1.fastq.gz /shared/read-pair/sample_R2.fastq.gz inputs/
mona restore
mona check
```

`mona restore` verifies the local FASTQs against `mona.lock` and downloads `refs/mt.fa.gz`; `mona check` confirms every locked file offline.

## Register a direct URL

Use `mona add url` for a shareable HTTP, HTTPS, or FTP link that serves the file directly without credentials or pre-signed tokens. For example, register the UCSC hg38 chromosome sizes file using its published MD5 from the [UCSC MD5 inventory](https://hgdownload.soe.ucsc.edu/goldenPath/hg38/bigZips/md5sum.txt):

```sh
mona add url https://hgdownload.soe.ucsc.edu/goldenPath/hg38/bigZips/hg38.chrom.sizes \
  --out refs/hg38.chrom.sizes --checksum md5:c42e9f75fff906c6a7143cb2fac86602
mona fetch refs/hg38.chrom.sizes
mona lock refs/hg38.chrom.sizes
```

`--checksum` is optional and accepts `md5:<hex>` or `sha256:<hex>` for the downloaded bytes. When present, both `mona fetch` and `mona lock` verify it.

## Update a direct URL

Replace an existing URL source at the same `out` path with `mona add --replace url` (add `--dry-run` first to preview the change, and pass `--checksum` if expected):

```sh
mona add --dry-run --replace url <NEW_URL> --out refs/hg38.chrom.sizes
mona add --replace url <NEW_URL> --out refs/hg38.chrom.sizes
```

Choose the next step based on whether the new URL serves the same bytes or a new revision:

=== "Same bytes (mirror)"

    Keep the existing file on disk, re-lock it under the updated source, and verify the new URL in a fresh checkout without the file present:

    ```sh
    mona lock refs/hg38.chrom.sizes
    ```

    In a fresh checkout of that commit:

    ```sh
    mona restore refs/hg38.chrom.sizes
    ```

=== "New bytes (new revision)"

    Move the existing file aside so `mona fetch` downloads the new bytes, then lock the replacement:

    ```sh
    mv refs/hg38.chrom.sizes ../hg38.chrom.sizes.bak
    mona fetch refs/hg38.chrom.sizes
    mona lock refs/hg38.chrom.sizes
    ```
