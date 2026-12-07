# Restoring and verifying

Reproduce a project's inputs from `mona.toml` and `mona.lock`, restore only the files a job requires, and verify data and metadata integrity offline or in CI.

## Restore a project

From a project directory containing `mona.toml` and `mona.lock`, place any `kind = "local"` files at their declared `out` paths, then restore remote inputs and verify:

```sh
mona sync --locked
mona check
```

`mona sync --locked` checks that the paths in `mona.toml` and `mona.lock` match across the whole project before transferring data. It reuses matching files already on disk (`present`) and downloads missing remote files (`restored`), verifying each file's size and SHA-256 before placing it at `out`. `mona check` verifies every locked file on disk against `mona.lock`.

## Restore a subset of files

For large multi-sample projects or compute nodes that only need specific inputs, pass the exact project-relative `OUT` paths to `mona sync --locked`. Use `--jobs N` to adjust concurrent downloads (default `4`):

```sh
mona sync --locked --jobs 8 refs/mt.fa.gz fastq/sample_R1.fastq.gz
```

When running from outside the project directory—such as inside a pipeline wrapper or batch script—pass `--project DIR` while keeping each `OUT` path relative to the project root:

```sh
mona --project /scratch/runs/rnaseq-analysis sync --locked --jobs 8 \
  refs/mt.fa.gz fastq/sample_R1.fastq.gz
```

## Verify offline and in CI

`mona check` verifies the bytes already on disk against `mona.lock`. It works offline without `mona.toml`.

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
refs/mt.fa.gz	ok	f446a3d571e05d3ded44bf1d6c630fdced5e584c6651cf31f62fd4e13cbd1574
```

</div>

To verify that the declared and locked paths match in CI without opening any data files, run:

```sh
mona check --manifest
```

The command exits `0` when `mona.lock` exists and every entry is `locked`, or `1` if `mona.lock` is missing or any entry is `unlocked` or `removed`.

To verify bytes retrieved from published sources, copy `mona.toml` and `mona.lock` into an empty directory and run `mona --project DIR sync --locked OUT ...` for the published paths. Each downloaded file must match the size and SHA-256 recorded in `mona.lock`.

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| `mona sync --locked` exits `1` with `Missing local input: supply the file at this path` | A `kind = "local"` input is absent at `out` and cannot be downloaded from a remote source. | Place the expected file at `OUT` and re-run `mona sync --locked`. |
| `mona sync --locked` exits `1` with `Existing destination conflicts with expected bytes` | A file already on disk at `OUT` differs in size or SHA-256 from `mona.lock`. Existing files and the lock remain untouched. | Move the conflicting file aside; re-run `mona sync --locked OUT` for remote inputs, or place the expected copy and run `mona check OUT` for `local` inputs. To adopt new bytes intentionally, see [Updating and publishing](updating-and-publishing.md#adopt-replacement-bytes-in-a-new-revision). |
| `mona sync --locked` reports manifest drift, or `mona check --manifest` exits `1` with `unlocked` or `removed` | A path appears in only one of `mona.toml` and `mona.lock`. | To reproduce an existing analysis, use the matching `mona.toml` and `mona.lock` from the same revision. To record intentional path changes, run `mona check --manifest` to inspect differences, then run `mona sync OUT ...` or `mona sync --prune` (see [Updating and publishing](updating-and-publishing.md)). |
| `mona check` exits `1` with `missing`, `mismatch`, or `unreadable` | The file on disk is absent (`missing`), differs from its locked size or SHA-256 (`mismatch`), or cannot be read as a regular file (`unreadable`). | For remote inputs (`missing` or `mismatch`), remove any corrupt file and run `mona sync --locked OUT`. For `local` inputs or `unreadable` paths, fix permissions or supply an intact copy and re-run `mona check`. |

See [Updating and publishing](updating-and-publishing.md) when you need to add inputs, prune stale lock records, or adopt updated remote bytes.
