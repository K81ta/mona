# Updating and publishing

Update declarations in `mona.toml`, refresh or prune `mona.lock` without re-hashing unrelated files, and publish private local inputs to public archives while keeping every analysis path intact.

## Add or update one input without re-hashing the rest

Register a new input (for example, preview with `mona add ensembl:116/homo_sapiens --dry-run ...`), inspect drift with `mona check --manifest`, and fetch and lock only the new path:

```sh
mona add ensembl:116/homo_sapiens/GRCh38.p14 \
  --file 'fasta/homo_sapiens/dna/Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz' \
  --out refs/mt.fa.gz

mona check --manifest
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
mona sync refs/mt.fa.gz
```

Passing explicit `OUT` arguments to `mona sync` hashes only the named paths and carries every unselected record forward—even if unselected files are absent on disk. Use `mona sync --update OUT ...` to update existing records.

## Remove inputs and prune the lock

Delete the obsolete `[[input]]` entries from `mona.toml` and run `mona check --manifest`:

```sh
mona check --manifest
```

Any path still in `mona.lock` but absent from `mona.toml` appears as `removed`. Drop those stale records with `--prune`:

```sh
mona sync --prune
```

!!! note
    `mona sync --prune` drops undeclared records from `mona.lock` without opening any data files and leaves existing files on disk untouched. Running `mona sync` with no arguments also drops undeclared records after syncing all declared files.

## Publish local files without changing pipeline paths

Keep each `out` path fixed so Snakemake, Nextflow, and analysis scripts need zero edits. Switch each `source` from `local` to its public archive location, then use the original `mona.lock` to verify the published bytes.

=== "Single file (replace)"

    Update a single-file `out` (a direct URL, one-file reference, or one Zenodo file) with `mona replace` (preview with `mona replace OUT SOURCE --dry-run`), then verify the published source in a clean directory:

    ```sh
    mona replace refs/hg38.chrom.sizes \
      https://hgdownload.soe.ucsc.edu/goldenPath/hg38/bigZips/hg38.chrom.sizes \
      --checksum md5:c42e9f75fff906c6a7143cb2fac86602

    # After copying the updated mona.toml and original mona.lock into an empty directory:
    mona --project /path/to/clean-dir sync --locked refs/hg38.chrom.sizes
    ```

=== "Paired-end reads (edit mona.toml)"

    Keep existing local paths such as `fastq/sample_R1.fastq.gz` and `fastq/sample_R2.fastq.gz` by looking up the run with `mona search reads:SRR1039509@submitted` and editing each `source` in `mona.toml`:

    ```toml title="mona.toml"
    version = 6

    [[input]]
    out = "fastq/sample_R1.fastq.gz"
    source = { kind = "reads", archive = "ena", run = "SRR1039509", distribution = "submitted", member = "SRR1039509_1.fastq.gz" }

    [[input]]
    out = "fastq/sample_R2.fastq.gz"
    source = { kind = "reads", archive = "ena", run = "SRR1039509", distribution = "submitted", member = "SRR1039509_2.fastq.gz" }
    ```

    Copy the updated `mona.toml` and the original `mona.lock` into an empty directory, then verify both files against the archive:

    ```sh
    mona --project /path/to/clean-dir sync --locked \
      fastq/sample_R1.fastq.gz fastq/sample_R2.fastq.gz
    ```

!!! note "Why verify in a clean directory?"
    `mona sync --locked` reuses an existing matching file on disk without contacting the remote archive, so verifying against the archive requires running it where those target files are absent.

!!! warning "Recompressed archive files"
    Archives often recompress generated FASTQs (such as `ena_fastq`), changing their compressed size or SHA-256 and causing `mona sync --locked` to fail with a mismatch while leaving existing files untouched. Prefer `submitted` when matching original local files, or [adopt the replacement bytes in a new revision](#adopt-replacement-bytes-in-a-new-revision).

## Adopt replacement bytes in a new revision

Update the `source` in `mona.toml` (`mona replace` or direct edit), move or remove the existing file at `OUT` (since `mona sync --update` reads files already on disk), then fetch and lock the replacement:

```sh
mona sync --update refs/mt.fa.gz
```

For more on configuring reads, references, and direct URLs, see [Sequencing reads](sequencing-reads.md), [References and annotations](reference-data.md), and [Local files and direct URLs](local-and-urls.md). Once your changes are locked, verify reproduction with [Restoring and verifying](restoring-and-verifying.md).
