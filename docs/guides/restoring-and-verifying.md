# Restoring and verifying

Reproduce an analysis checkout from its committed `mona.toml` and `mona.lock`, restore only the files a job requires, and verify data and metadata integrity offline or in CI.

## Restore a full checkout

Start from the analysis repository URL and the exact commit or tag you want to reproduce.

1. Clone the repository and check out the target revision:

    ```sh
    git clone <repo-url> rnaseq-analysis
    cd rnaseq-analysis
    git checkout v1.2.0
    ```

2. If the manifest declares any `kind = "local"` inputs, copy those files into their declared `out` paths inside the checkout.
3. Restore all remote inputs and verify every file against `mona.lock`:

    ```sh
    mona restore
    mona check
    ```

`mona restore` checks that `mona.toml` and `mona.lock` agree across the whole project before transferring data, reuses matching files already on disk (`present`), and downloads missing remote files (`restored`), verifying each file's size and SHA-256 before placing it at `out`. `mona check` confirms every locked file on disk matches `mona.lock`.

## Restore a subset of files

For large multi-sample projects or compute nodes that only need specific inputs, pass the exact project-relative `OUT` paths to `mona restore`. Use `--jobs N` to adjust concurrent downloads (default `4`):

```sh
mona restore --jobs 8 refs/mt.fa.gz fastq/sample_R1.fastq.gz
```

When running from outside the checkout—such as inside a pipeline wrapper or batch script—pass `--project DIR` before the subcommand while keeping each `OUT` path relative to the project root:

```sh
mona --project /scratch/runs/rnaseq-analysis restore --jobs 8 \
  refs/mt.fa.gz fastq/sample_R1.fastq.gz
```

## Verify offline and in CI

`mona check` verifies data files completely offline using only `mona.lock` and the files on disk—it works even in a lock-only checkout without `mona.toml`.

=== "Full project"

    ```sh
    mona check
    ```

=== "Selected paths"

    ```sh
    mona check refs/mt.fa.gz fastq/sample_R1.fastq.gz
    ```

<div class="mona-tsv" role="region" aria-label="Offline check output table" tabindex="0" markdown="block">

```text
out	status	sha256
fastq/sample_R1.fastq.gz	ok	9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08
refs/mt.fa.gz	ok	f446a3d571e05d3ded44bf1d6c630fdced5e584c6651cf31f62fd4e13cbd1574
```

</div>

To verify manifest-vs-lock consistency in CI without opening any data files, run `mona status --check`. It exits `0` when `mona.lock` exists and every entry is `locked`, and exits `1` if `mona.lock` is missing or any entry is `unlocked`, `source-changed`, or `removed`:

```yaml title=".github/workflows/mona.yml"
name: Check mona lock

on: [push, pull_request]

jobs:
  verify-lock:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: astral-sh/setup-uv@v5
      - run: uv tool install mona-biodata
      - run: mona status --check
```

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| `mona restore` exits `1` with `Missing local input: supply the file at this path` | A `kind = "local"` input is absent at `out` and cannot be downloaded from a remote source. | Place the expected file at `OUT` and re-run `mona restore`. |
| `mona restore` exits `1` with `Existing destination conflicts with expected bytes` | A file already on disk at `OUT` differs in size or SHA-256 from `mona.lock`. Existing files and the lock remain untouched. | Move or remove the differing file so `mona restore` can fetch the locked bytes, or run `mona lock OUT` if the new bytes are intentional. |
| `mona restore` or `mona status --check` exits `1` with `unlocked`, `source-changed`, or `removed` | `mona.toml` and `mona.lock` are out of sync after an edit or unrecorded addition. | Run `mona status` to inspect differences, then run `mona lock OUT ...` for new or changed inputs, `mona lock --prune` for removed entries, or `mona lock` to rebuild the full lock. |
| `mona check` exits `1` with `missing`, `mismatch`, or `unreadable` | The file on disk is absent (`missing`), differs from its locked size or SHA-256 (`mismatch`), or cannot be read as a regular file (`unreadable`). | For remote inputs (`missing` or `mismatch`), remove any corrupt file and run `mona restore OUT`. For `local` inputs or `unreadable` paths, fix permissions or supply an intact copy and re-run `mona check`. |

See [Updating and publishing](updating-and-publishing.md) when you need to add inputs, prune stale lock records, or adopt updated remote bytes.
