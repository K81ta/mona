# Updating and publishing

Update declarations in `mona.toml`, refresh or prune `mona.lock` without re-hashing unrelated files, and publish private local inputs to public archives while keeping every analysis path intact.

## Add or update one input without re-hashing the rest

When a project already has locked inputs, register a new input with `mona add`, inspect drift with `mona status`, and fetch and lock only the new path.

1. Preview the change with `--dry-run` if you want to verify the destination and source before editing `mona.toml`:

    ```sh
    mona add --dry-run reference --provider ensembl --species homo_sapiens \
      --assembly GRCh38 --release 116 --format fasta \
      --file 'fasta/homo_sapiens/dna/Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz' \
      --out refs/mt.fa.gz
    ```

2. Write the new `[[input]]` entry to `mona.toml`:

    ```sh
    mona add reference --provider ensembl --species homo_sapiens \
      --assembly GRCh38 --release 116 --format fasta \
      --file 'fasta/homo_sapiens/dna/Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz' \
      --out refs/mt.fa.gz
    ```

3. Check manifest-vs-lock status:

    ```sh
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

4. Fetch only the new file and record its size and SHA-256 in `mona.lock`:

    ```sh
    mona fetch refs/mt.fa.gz
    mona lock refs/mt.fa.gz
    ```

Passing explicit `OUT` arguments to `mona lock` hashes only the named paths and updates their records while carrying every unselected record forward—even if those unselected files are not currently on disk.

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

    When replacing a single-file `out` (a direct URL or a one-file reference selection), preview and apply the updated `source` with `mona add --replace`. This updates `mona.toml` while leaving files on disk and `mona.lock` intact.

    ```sh
    mona add --replace --dry-run url \
      https://hgdownload.soe.ucsc.edu/goldenPath/hg38/bigZips/hg38.chrom.sizes \
      --checksum md5:c42e9f75fff906c6a7143cb2fac86602 \
      --out refs/hg38.chrom.sizes

    mona add --replace url \
      https://hgdownload.soe.ucsc.edu/goldenPath/hg38/bigZips/hg38.chrom.sizes \
      --checksum md5:c42e9f75fff906c6a7143cb2fac86602 \
      --out refs/hg38.chrom.sizes
    ```

=== "Paired-end reads (edit mona.toml)"

    Because `mona add reads` places files under `DIR/RUN/MEMBER`, keep existing local paths such as `fastq/sample_R1.fastq.gz` and `fastq/sample_R2.fastq.gz` by editing each `source` in `mona.toml` to point to the concrete run and member:

    ```toml title="mona.toml"
    version = 5

    [[input]]
    out = "fastq/sample_R1.fastq.gz"
    source = { kind = "reads", archive = "ena", run = "SRR1039509", distribution = "ena_fastq", member = "SRR1039509_1.fastq.gz" }

    [[input]]
    out = "fastq/sample_R2.fastq.gz"
    source = { kind = "reads", archive = "ena", run = "SRR1039509", distribution = "ena_fastq", member = "SRR1039509_2.fastq.gz" }
    ```

Once `mona.toml` points to the public sources:

1. With the original files still on disk, re-lock the updated paths (for example, the paired-end reads above) to bind their original byte sizes and SHA-256 digests to the new sources:

    ```sh
    mona lock fastq/sample_R1.fastq.gz fastq/sample_R2.fastq.gz
    ```

2. Commit `mona.toml` and `mona.lock` together.
3. Verify the published remote files in a fresh checkout where those target files are not yet on disk:

    ```sh
    mona --project /path/to/fresh-checkout restore \
      fastq/sample_R1.fastq.gz fastq/sample_R2.fastq.gz
    ```

!!! note "Why verify in a fresh checkout?"
    `mona restore` reuses an existing matching file on disk without contacting the remote archive, so verifying against the archive requires running `restore` where those target files are absent.

!!! warning "Recompressed archive files"
    If an archive recompresses a FASTQ, its compressed size or SHA-256 will differ and `mona restore` will fail with a mismatch while leaving existing files untouched. Either pick the distribution serving the original bytes (such as `submitted`) or [adopt the replacement bytes in a new revision](#adopt-replacement-bytes-in-a-new-revision).

## Adopt replacement bytes in a new revision

When you intend to switch to updated remote bytes (such as a new release or an archive-recompressed file):

1. Update the `source` in `mona.toml` with `mona add --replace ...` or by editing the file directly.
2. Move the existing file aside so `mona fetch` downloads from the updated recipe instead of treating the old file as present:

    ```sh
    mv refs/mt.fa.gz refs/mt.fa.gz.old
    ```

3. Fetch the replacement and record its new size and SHA-256 in `mona.lock`:

    ```sh
    mona fetch refs/mt.fa.gz
    mona lock refs/mt.fa.gz
    ```

For more on configuring reads, references, and direct URLs, see [Sequencing reads](sequencing-reads.md), [References and annotations](reference-data.md), and [Local files and direct URLs](local-and-urls.md). Once your changes are locked and committed, verify reproduction with [Restoring and verifying](restoring-and-verifying.md).
