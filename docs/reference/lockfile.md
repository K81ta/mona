# Lockfile and metadata cache

`mona.lock` is generated UTF-8 JSON. `mona add` and `mona lock` record file selections and available digests. `mona install --pin` fills in missing digests from complete source transfers. Plain `mona install` restores the recorded files without rewriting the lock.

## Fields in mona.lock

| Field | Meaning |
| --- | --- |
| `lock_version` | Integer `3`. |
| `directory` | Effective default dataset directory from the manifest. |
| `datasets` | Object keyed by unique dataset name. |
| `datasets[NAME].category` | `reference`, `reads`, `url`, or `local`. |
| `datasets[NAME].spec` | Normalized declaration, including selection and any placement override. |
| `datasets[NAME].resolved` | Concrete reference provider, assembly, release, and annotation identifier where applicable. |
| `datasets[NAME].files` | Selected files, each with a project-relative `path`. |

All file paths start at the project directory, including paths outside the default dataset directory that were set with `out` or `out_dir`. mona serializes datasets by name and files by path. It omits timestamps and skips writing the lock if its serialized content is unchanged.

### File records

| Field | Meaning |
| --- | --- |
| `path` | Project-relative path mona installs or verifies in place. |
| `size_bytes` | Exact byte count when available. Omitted if unknown. |
| `checksum` | Content digest in `md5:<hex>` or `sha256:<hex>` form. An omitted field marks an unpinned file. |
| `bsd_sum` | Published BSD sum and block count, stored as `[sum, blocks_1KiB]` when available. The block count does not supply an exact size. |
| `member` | Distribution-relative name of an archive file, independent of its local destination. |
| `url` | Stable archive transfer URL when available. Omitted for expiring URLs. |
| `archive`, `run` | Actual source archive and run for a reads file. |
| `experiment`, `sample`, `geo_sample` | Sequencing experiment, archive sample, and GEO sample identifiers when available. |

Direct URL declarations store the source in `spec.url` and have no archive locator. Local declarations store the source in `spec.path`, which matches the file record's `path`. Their records include the byte count and SHA-256.

### How mona records digests

- **Published MD5 or SHA-256.** mona records the published digest during registration or locking.
- **Remote files without a published content digest.** mona records the exact size and BSD sum if available. `mona install --pin` verifies that metadata on the first complete transfer and saves SHA-256 before publishing the file.
- **Local files.** mona reads the declared source when registering it, changing its path, or explicitly refreshing the dataset.

Only share a lock once every file has a content digest. To check readiness across the project, run `mona lock` and check that every `unpinned_files` value is zero. [Registration and lock summaries](../commands.md#registration-and-lock-summaries)

## Use the paths in a pipeline

List all files planned for `rnaseq` before downloading. The lock preserves single-end and extra unpaired FASTQs alongside other members.

```sh
jq -r '.datasets["rnaseq"].files[].path' mona.lock
```

Verify the installed bytes offline.

```sh
mona install --check --only rnaseq
```

The offline check prints TSV with `name`, `path`, `status`, and `checksum`. The statuses are `missing`, `unreadable`, `unpinned`, `ok`, and `mismatch`. The checksum column gives the locked digest or remains empty when none is recorded. [Offline check statuses and exit codes](../commands.md#verify-offline)

## Transfer locations and metadata cache

For missing remote files, mona tries the recorded stable URL if present. For an archive member with an expiring URL, it requests the location just before transfer. After normal retries fail for an archive transfer, mona can renew the location once for that exact member. It keeps the locked identity, paths, size, digests, and run list. It does not try another distribution, renew a URL after a verified digest mismatch or local I/O failure, or look up a new run list during installation. Direct URL inputs have no archive fallback.

Renewed and signed archive URLs stay out of the lock. The lock stores file identities, not a copy of the upstream data. An archive can remove a locked member, in which case installation fails if the file is missing. Supply local inputs separately.

Search and resolution cache public archive responses under `~/.cache/mona` by default. Set `MONA_CACHE_DIR` to change the cache location. [Cache behavior and NCBI credentials](../commands.md#cache-and-credentials)
