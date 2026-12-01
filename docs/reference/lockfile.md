# Lockfile and metadata cache

`mona.lock` is generated UTF-8 JSON. `mona add` and `mona lock` record file selections and available digests. `mona install --pin` fills in missing digests from complete source transfers. Plain `mona install` restores the recorded files without rewriting the lock. This page describes schema version `3`, separate from the mona package version. See the [v1.x compatibility contract](../project/product-specification.md#v1x-schema-compatibility) and the [matching manifest schema](../manifest.md).

## Fields in mona.lock

| Field | JSON type | Meaning |
| --- | --- | --- |
| `lock_version` | Integer | Schema version `3`. |
| `directory` | String | Effective default dataset directory from the manifest, relative to the project root. |
| `datasets` | Object | Map from unique dataset names to records. May be empty. |
| `datasets[NAME].category` | String | `reference`, `reads`, `url`, or `local`, from the manifest. |
| `datasets[NAME].spec` | Object | Normalized snapshot of the [declaration](../manifest.md), with the same field names and value types. Includes selectors, any declared checksum, and any placement override. An omitted reads `format` is recorded as `ena_fastq`. Reference `files` patterns and local `paths` are sorted. |
| `datasets[NAME].resolved` | Object | Concrete source identity for a reference. Required for `reference` and omitted for other categories. |
| `datasets[NAME].files` | Nonempty array of objects | Concrete selected files, each with a project-relative `path`. A direct URL has one file. A local input has one record per declared path. |

The table lists required fields unless marked otherwise. All file paths start at the directory containing `mona.toml`, including paths outside the default dataset directory that were set with `out` or `out_dir`. mona serializes datasets by name and files by path. The order of provider results does not change the serialized lock. mona omits timestamps and skips writing the lock if its serialized content is unchanged.

### Resolved reference records

Each reference's `resolved` object has a `provider` string (`ncbi_refseq`, `ncbi_genbank`, `ensembl`, or `gencode`). It includes the following fields where applicable. Consult `spec` for the requested selectors and each file's `member` for its distribution-relative name.

| Field | JSON type | Meaning |
| --- | --- | --- |
| `assembly` | String | Resolved assembly accession or provider assembly name. |
| `release` | String | Resolved provider release identifier. |
| `annotation` | String | Resolved provider annotation identifier. |
| `species` | String | Provider species name. |
| `taxon` | Positive integer | NCBI taxonomy ID. |
| `distribution` | String | Identifier of the concrete provider distribution, which may be a stable URL. |

### File records

| Field | JSON type | Meaning |
| --- | --- | --- |
| `path` | String | Required project-relative path mona installs or verifies in place. |
| `size_bytes` | Nonnegative integer | Exact byte count, required for local files and omitted for remote files when unknown. |
| `checksum` | String | Expected content digest in `md5:<32 hex digits>` or `sha256:<64 hex digits>` form. Omitted for an unpinned remote file. Required SHA-256 for local files. |
| `checksum_source` | String | Origin of `checksum`. See the values below. Omitted for unpinned files and possibly absent in older schema-version-3 records with unknown provenance. |
| `bsd_sum` | Array of two integers | Published BSD sum and 1 KiB block count `[sum, blocks_1KiB]`, when available for a remote file. The sum is 16-bit. The nonnegative block count does not supply an exact size or pin a file. |
| `member` | String | Required for `reference` and `reads`. Distribution-relative archive filename or path, independent of its project destination. |
| `url` | String | Stable transfer URL for a `reference` or `reads` member, when available. Omitted for expiring URLs. |
| `archive` | String | Required for `reads`. Actual source archive, `ena` or `ncbi`. |
| `run` | String | Required for `reads`. Sequencing run accession. |
| `experiment` | String | Sequencing experiment accession for `reads`, when available. |
| `sample` | String | Archive sample identifier for `reads`, when available. |
| `geo_sample` | String | GEO sample accession for `reads`, when available. |

Direct URL records store the source in `spec.url`. For local records, mona normalizes a single file to `spec.path`, including when the manifest uses a one-element `paths` array. It records multiple files in `spec.paths` in sorted path order. Each `files[].path` matches one declared project-relative path. Reads records store the requested accession and format in `spec.accession` and `spec.format`, and the resolved run and distribution member in each file record.

### How mona records digests

| `checksum_source` value | Meaning |
| --- | --- |
| `provider-published` | mona obtained the digest of the distributed bytes from provider metadata during registration or locking. |
| `user-declared` | The manifest author supplied the expected MD5 or SHA-256 for a direct URL. This value is required when `spec.checksum` is set, and the file's `checksum` must match it. mona checks the digest on the first transfer, even if it came from a separate provider page or checksum inventory. |
| `first-acquisition` | `mona install --pin` measured SHA-256 on the first complete source transfer after verifying available size and BSD sum. Subsequent acquisitions verify against that digest. |
| `local-measurement` | mona measured SHA-256 in place when it first locked the local declaration or explicitly refreshed it. |

An older schema-version-3 record can have a digest with no `checksum_source`. Verify it using `checksum` and treat its origin as unknown. Size and BSD sum alone do not pin a file.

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
