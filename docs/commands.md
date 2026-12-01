---
title: Command reference
---

# Command reference

Search works in any directory. For `add`, `lock`, and all install modes, mona finds the nearest `mona.toml` by walking up from the working directory. All relative paths start at the directory containing that manifest. If mona finds none, create one with `mona init`. Append `--help` to any command or subcommand to list its options.

## Initialize a project

```text
mona init [--directory DIR]
```

Create a minimal `mona.toml` in the current directory. `DIR` sets the default dataset directory and defaults to `data`. If a manifest is already present in the current directory, mona reports its path and leaves it unchanged. The command leaves Git settings and ignore rules alone.

## Search public data

```text
mona search reference [QUERY] [reference filters] [--file GLOB]...
mona search reads ACCESSION [--format FORMAT]
```

**References.** Supply a catalog query, filters, or both. The same named filters apply to `add reference`. See the [reference dataset fields](manifest.md#reference-datasets) for TOML equivalents.

| Option | Value |
| --- | --- |
| `--provider` | `ncbi_refseq`, `ncbi_genbank`, `ensembl`, or `gencode` |
| `--assembly` | A versioned `GCF_` or `GCA_` accession or a provider-supported assembly name |
| `--species`, `--taxon` | A provider-recognized species name or positive integer NCBI taxonomy ID |
| `--release`, `--annotation` | Provider release or annotation identifier |
| `--format` | Reference file format, such as `fasta` or `gtf` |
| `--file` | Case-sensitive glob matching a file path within the distribution. Quote patterns in the shell and repeat the option to match more than one pattern. |

```sh
mona search reference --provider ncbi_refseq --assembly GCF_002263795.3
```

The TSV columns are `provider`, `species`, `taxon`, `assembly`, `release`, `annotation`, `format`, and `file`, in that order. Copy the `file` value to `add reference --file`. A reference search with no matches prints only the header.

**Reads.** Supply the full accession. Search one format at a time. Use `ena_fastq` (the default), `submitted`, or `sra` to select a [distribution format](reference/supported-data.md#sequencing-reads).

| Accession type | Accepted prefixes |
| --- | --- |
| Run | `SRR`, `ERR`, `DRR` |
| Experiment | `SRX`, `ERX`, `DRX` |
| Study | `SRP`, `ERP`, `DRP` |
| Archive sample | `SRS`, `ERS`, `DRS` |
| BioProject | `PRJNA`, `PRJEB`, `PRJDB` |
| BioSample | `SAMN`, `SAMEA`, `SAMD` |
| GEO series or sample | `GSE`, `GSM` |

```sh
mona search reads SRX017289 --format submitted
```

The TSV columns are `accession`, `run`, `experiment`, `sample`, `geo_sample`, `archive`, `format`, `file`, `size_bytes`, `checksum`, and `status`, in that order. Each available member has an `ok` row. A run missing the format has an `unavailable` row. An empty field indicates missing metadata. Reporting unavailable formats succeeds, while an accession with no identifiable public runs exits 2.

Search prints results to stdout and diagnostics to stderr. Only reference catalogs and reads catalogs support search. Declare direct URL and local inputs with `add url` and `add local`.

## Register a dataset

```text
mona add reference --name NAME [reference filters] [--file GLOB]... [--out PATH | --out-dir DIR]
mona add reads ACCESSION --name NAME [--format FORMAT] [--out PATH | --out-dir DIR]
mona add url URL --name NAME [--checksum DIGEST] [--out PATH | --out-dir DIR]
mona add local PATH [PATH ...] --name NAME
```

```sh
mona add reference --provider ncbi_refseq --assembly GCF_002263795.3 \
  --file 'GCF_002263795.3_ARS-UCD2.0_genomic.fna.gz' --name genome --out refs/genome.fa.gz
mona add reads SRX017289 --format submitted --name reads --out-dir fastq/rnaseq
mona add url https://example.org/targets.bed.gz --name targets
mona add local raw/sample_R1.fastq.gz raw/sample_R2.fastq.gz --name sample
```

Use a unique name across all four categories. `add` registers the declaration and selected files in `mona.toml` and `mona.lock`. For remote inputs it only uses metadata. For a direct HTTP or HTTPS URL, mona can read the exact size and a published digest in a header-only request. Use `--checksum DIGEST` to declare an expected `md5:<32 hex digits>` or `sha256:<64 hex digits>` for the bytes at the URL, including a digest published elsewhere. mona verifies it on the first download. For local inputs, pass one project-relative path or list several paths to register the files under one name. mona hashes each file in place. Substitute your own stable URL and existing local files in these examples. [Local and URL declaration fields](manifest.md#local-and-url-datasets)

A reference registration must identify one distribution. If several match, use the listed distributions to narrow the provider, release, assembly, or annotation. Within the matching distribution, each `--file` glob must match at least one member. mona selects the union without duplicates. Without a pattern, mona selects all files matching the other filters within the distribution. Only `--out` requires exactly one file. A reads registration requires the chosen format for every selected run and defaults to `ena_fastq`.

Use `--out` for one exact filename and `--out-dir` to replace the default dataset directory while preserving the member layout. Local inputs stay at their declared paths. [Placement fields and examples](manifest.md#placement)

| Registration state | Result |
| --- | --- |
| Unused name in a consistent project | Register the dataset and report its summary. An empty manifest can create its first lock. |
| Identical declaration and placement with a matching lock | Report the stored summary without archive lookups or writes. |
| Existing name with a different declaration or placement | List the differing fields and exit 2. Edit the manifest and run `mona lock --refresh NAME` to update the existing entry. |
| Missing lock, missing entry, or valid lock that differs from the manifest | Report the inconsistency and exit 2. Use `mona lock` for a missing lock, additions, or removals, or `mona lock --refresh NAME` for edits to an existing entry. |
| Invalid JSON or invalid record in `mona.lock` | Exit 2. Restore the manifest and lock from a valid project revision. |

A validation or selection failure leaves both project files intact. mona saves the updated manifest before the updated lock. If interrupted between the two saves, run `mona lock`.

## Resolve or refresh a lock

```text
mona lock [--refresh NAME]...
```

Use `mona lock` for new or removed declarations, or to create a missing lock. It reuses unchanged entries. If an existing declaration differs from its normalized snapshot, `mona lock` names the input and the changed fields, directs you to `mona lock --refresh NAME`, and exits without writing the lock. Locking uses metadata for remote files. It never downloads or changes installed data.

Use `mona lock --refresh NAME` to adopt an edit to an existing declaration or to deliberately re-resolve an unchanged input. The name must already be locked and still appear in the manifest. Only explicitly selected entries are re-resolved. Pending additions, removals, and edits to other names remain pending. Repeat `--refresh NAME` to refresh more than one name in the same command. Installation requires the full lock to match the manifest, even when it uses `--only` to select files. If the lock contains invalid JSON or an invalid record, restore `mona.toml` and `mona.lock` from a valid project revision.

| Change or command | Lock behavior |
| --- | --- |
| Comments, whitespace, key order | Retain existing selections. |
| `out`, `out_dir`, category, selector, source URL, expected checksum, or local paths change | Ordinary `mona lock` fails for an existing name. Use `--refresh NAME` to re-resolve the edited declaration. |
| Declaration added | Resolve it with ordinary `mona lock`. `--refresh` accepts only previously locked names. |
| Declaration removed | Remove its lock entry and leave the files on disk. |
| `mona lock --refresh NAME` for an archive | Query the catalog again for that input, including when only placement changed. Report changes to membership or published metadata. If no new digest is available, reuse the recorded digest and provenance for the same member unless metadata indicates a content change. A new or changed member without a published digest remains unpinned. |
| `mona lock --refresh NAME` for a direct URL | Resolve the URL again. Record the current declared expectation or published digest when available. If neither is available, the file is unpinned until `mona install --pin`. |
| `mona lock --refresh NAME` for a local input | Recompute SHA-256 and byte size for each declared path. |

The lock records one default `directory` for the project. If you change it, refresh all previously locked inputs that rely on default placement in the same command, using repeated `--refresh NAME`. A refresh that selects only inputs with explicit placement leaves the pending directory change untouched. If you are also removing an input that uses the old default, process the removal with the old `directory` before changing it. If all retained inputs already have explicit paths or output directories, ordinary `mona lock` can adopt the new default directory.

Review the diff before installing. Locking leaves existing files in place, including when their expected bytes change. A metadata, selection, or validation failure, including a destination collision across any entries in the proposed lock, preserves the previous lock. [Product specification](project/product-specification.md#deliberate-updates-and-deterministic-locks)

### Registration and lock summaries

`add` reports only the requested dataset. `lock` reports every dataset, including unchanged entries. Both print a UTF-8 TSV with LF line endings and the same column order.

```text
name	runs	files	known_bytes	unknown_size_files	unpinned_files	destination
```

| Column | Meaning |
| --- | --- |
| `name` | Dataset name. |
| `runs` | Distinct sequencing runs for reads, empty for other categories. |
| `files` | Number of selected files. |
| `known_bytes` | Sum of known byte sizes. |
| `unknown_size_files` | Number of files without a size. A known size of zero contributes zero bytes and does not count as unknown. |
| `unpinned_files` | Number of files without a content digest. Use `mona install --pin` if any dataset has a positive count. |
| `destination` | Project-relative file path for `out` or a single local file. Empty for a local input with multiple paths. For other remote inputs, the project-relative dataset directory. Read `datasets[NAME].files[].path` in the lock for every exact file path. |

mona calculates the table from lock records without additional queries or reads of file contents. The full lock is ready to share when every dataset has zero unpinned files.

## Install files

```text
mona install [--only NAME]... [--jobs N]
mona install --pin [--only NAME]... [--jobs N]
mona install --check [--only NAME]...
```

Every mode validates declarations, lock consistency, placements, and collisions across the project first. If you are updating a project with a missing or stale lock, use [`mona lock` or `mona lock --refresh NAME`](#resolve-or-refresh-a-lock) as appropriate. If the lock contains invalid JSON or an invalid record, restore a valid project revision. To restore a specific dataset revision, start with its matching manifest and lock.

Without `--only`, the selection covers every dataset. Repeat `--only NAME` to select multiple datasets. No install mode reads unselected file contents or requests their transfer URLs. This lets you restore named remote datasets before separately supplied local files arrive. For online installation, `--jobs` sets the maximum concurrent transfers and defaults to four. Offline checks accept no `--jobs` option.

### Restore pinned files

Run plain `mona install` to restore a fully pinned selection. It verifies files already at the locked paths, downloads missing remote files, and verifies separately supplied local inputs in place. A missing or mismatched local file in scope makes installation fail. mona installs the original bytes and preserves the lock byte for byte.

If any selected file lacks an MD5 or SHA-256 digest, mona lists the unpinned names and paths and exits 2 before making any transfer. Use `mona install --pin` when defining those bytes. For reproduction, start with a fully pinned lock.

### Pin missing digests

`mona install --pin` restores and verifies pinned files without changing their expected digests. For each unpinned remote file, it obtains a complete transfer from the declared source, verifies available size and BSD sum metadata, and records SHA-256 from `first-acquisition` in the lock before publishing the file. A pre-existing file at the destination cannot establish the source digest.

mona resumes supported transfers for known-digest files. Incomplete unpinned transfers restart from the source. On partial failure, mona retains verified files and any newly verified digests, reports remaining unpinned names and paths, and exits 1. The next run reuses verified data without downloading it again.

If the destination contains different bytes, mona reports the path and both digests and preserves the existing destination. After first-use verification, it also preserves the verified download and its committed digest. Move the conflicting file aside, then rerun plain `mona install` for that pinned selection to publish the retained bytes without another transfer.

### Verify offline

List the expected paths from the lock, then check their bytes offline.

```sh
jq -r '.datasets["rnaseq"].files[].path' mona.lock
mona install --check --only rnaseq
```

`--check` makes no network requests or writes and does not require aria2c. It prints one TSV row per selected file with columns `name`, `path`, `status`, and `checksum`.

| Status | Meaning |
| --- | --- |
| `missing` | The file is absent. |
| `unreadable` | The file cannot be read. |
| `unpinned` | The file is readable but has no locked content digest. |
| `ok` | The file matches the locked content digest. |
| `mismatch` | The file differs from the locked content digest. |

The `checksum` column prints the locked expected digest when present. An empty field means that file has no locked digest, whatever its status. The check exits 1 if any selected row is not `ok`.

## Cache and credentials

Search and resolution cache public metadata under `~/.cache/mona`. Set `MONA_CACHE_DIR` to change the location. Online lookups reuse successful responses for up to 24 hours and 404 or 410 responses for up to five minutes. mona does not cache 403 responses. `mona lock --refresh NAME` explicitly queries the named dataset again. Set `NCBI_API_KEY` to supply credentials for HTTPS requests to NCBI Datasets and Entrez E-utilities. Keep credentials and temporary archive URLs out of project files. [Lockfile and URL behavior](reference/lockfile.md)

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Success, including a search with no matching references or a results table reporting unavailable formats. |
| 1 | Transfer, publication, verification, I/O, or upstream data failure. An offline check returns 1 for any selected file with a non-`ok` status. |
| 2 | Invalid usage, declaration, lock, or selection. Includes a stale lock and an unpinned selection in plain install. |
| 130 | Interrupted by the user. |

Diagnostics go to stderr. For worked examples, see the [task guides](guides/index.md).
