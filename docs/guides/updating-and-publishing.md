# Updating and publishing

Update declarations in `mona.toml`, refresh or prune `mona.lock` without re-hashing unrelated files, and publish private local inputs to public archives while keeping every analysis path intact.

## Add or update one input without re-hashing the rest

Register a new input (for example, preview with `mona add --dry-run reference ...`), inspect drift with `mona status`, and fetch and lock only the new path:

```sh
mona add reference --provider ensembl --species homo_sapiens \
  --assembly GRCh38 --release 116 --format fasta \
  --file 'fasta/homo_sapiens/dna/Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz' \
  --out refs/mt.fa.gz

mona status
```

<div class="mona-tsv" role="region" aria-label="Status table showing locked and unlocked inputs" tabindex="0" markdown="block">

```text
out	status
fastq/sample_R1.fastq.gz	locked
fastq/sample_R2.fastq.gz	locked
refs/mt.fa.gz	unlocked
```

</div>

```sh
mona fetch refs/mt.fa.gz
mona lock refs/mt.fa.gz
```

Passing explicit `OUT` arguments to `mona lock` hashes only the named paths and updates their records while carrying every unselected record forward—even if unselected files are absent on disk.

## Remove inputs and prune the lock

Delete the obsolete `[[input]]` entries from `mona.toml` and check `mona status`:

```sh
mona status
```

Any path still in `mona.lock` but absent from `mona.toml` appears as `removed`. Drop those stale records with `--prune`:

```sh
mona lock --prune
```

!!! note
    `mona lock --prune` drops undeclared records from `mona.lock` without opening any data files and leaves existing files on disk untouched. Running `mona lock` with no arguments also drops undeclared records by rebuilding the snapshot from every currently declared file.

## Publish local files without changing pipeline paths

Keep each `out` path fixed so Snakemake, Nextflow, and analysis scripts need zero edits, switch each `source` from `local` to its public archive location, and verify byte-for-byte identity against the original files.

=== "Single file (add --replace)"

    Update a single-file `out` (a direct URL or one-file reference) with `mona add --replace` (preview with `mona add --dry-run --replace url ...`), re-lock the original file on disk, then verify the published source in a clean directory:

    ```sh
    mona add --replace url \
      https://hgdownload.soe.ucsc.edu/goldenPath/hg38/bigZips/hg38.chrom.sizes \
      --checksum md5:c42e9f75fff906c6a7143cb2fac86602 \
      --out refs/hg38.chrom.sizes

    mona lock refs/hg38.chrom.sizes

    # In a clean directory containing mona.toml and mona.lock without refs/hg38.chrom.sizes:
    mona --project /path/to/clean-dir restore refs/hg38.chrom.sizes
    ```

=== "Paired-end reads (edit mona.toml)"

    Because `mona add reads` places files under `DIR/RUN/MEMBER`, keep existing local paths such as `fastq/sample_R1.fastq.gz` and `fastq/sample_R2.fastq.gz` by looking up the run with `mona search reads SRR1039509 --distribution submitted` and editing each `source` in `mona.toml`:

    ```toml title="mona.toml"
    version = 5

    [[input]]
    out = "fastq/sample_R1.fastq.gz"
    source = { kind = "reads", archive = "ena", run = "SRR1039509", distribution = "submitted", member = "SRR1039509_1.fastq.gz" }

    [[input]]
    out = "fastq/sample_R2.fastq.gz"
    source = { kind = "reads", archive = "ena", run = "SRR1039509", distribution = "submitted", member = "SRR1039509_2.fastq.gz" }
    ```

    With the original FASTQs still on disk, re-lock both paths and verify against the archive in a clean directory:

    ```sh
    mona lock fastq/sample_R1.fastq.gz fastq/sample_R2.fastq.gz

    # In a clean directory containing mona.toml and mona.lock without the FASTQs:
    mona --project /path/to/clean-dir restore \
      fastq/sample_R1.fastq.gz fastq/sample_R2.fastq.gz
    ```

!!! note "Why verify in a clean directory?"
    `mona restore` reuses an existing matching file on disk without contacting the remote archive, so verifying against the archive requires running `restore` where those target files are absent.

!!! warning "Recompressed archive files"
    Archives often recompress generated FASTQs (such as `ena_fastq`), changing their compressed size or SHA-256 and causing `mona restore` to fail with a mismatch while leaving existing files untouched. Prefer `submitted` when matching original local files, or [adopt the replacement bytes in a new revision](#adopt-replacement-bytes-in-a-new-revision).

## Adopt replacement bytes in a new revision

Update the `source` in `mona.toml` (`mona add --replace` or direct edit), move or remove the existing file at `OUT` (since `mona fetch` skips files already on disk), then fetch and lock the replacement:

```sh
mona fetch refs/mt.fa.gz
mona lock refs/mt.fa.gz
```

For more on configuring reads, references, and direct URLs, see [Sequencing reads](sequencing-reads.md), [References and annotations](reference-data.md), and [Local files and direct URLs](local-and-urls.md). Once your changes are locked, verify reproduction with [Restoring and verifying](restoring-and-verifying.md).
