---
title: Product specification
---

# Product specification

An analysis project commits its code, environment definition, `mona.toml`, and `mona.lock` to Git. The data can live elsewhere. In another checkout of the same revision, a researcher runs `mona restore` and uses the original analysis commands. Each declared input must be readable at the same project-relative path, with the same byte size and SHA-256.

## Project files

One manifest entry describes one file the analysis opens. Each `[[input]]` has a required `out` and a single `source`. The project-relative path in `out` includes the filename and identifies the entry across both project files. Two entries may use the same source at different destinations. Each destination must be unique, remain inside the project, and be usable as a file alongside all other declared paths.

| File | Contents | Writer |
| --- | --- | --- |
| `mona.toml` | One explicit acquisition recipe per file, including separately supplied local files. | Normally `mona init` or `mona add`, or an editor, script, or AI writing the same format |
| `mona.lock` | One record per `out`, containing exactly `source`, `size_bytes`, and `sha256` for the concrete source, measured byte size, and measured SHA-256. | `mona lock` |

mona v0.6.0 uses format 5 for both files. Require the top-level integer `version = 5` in `mona.toml` alongside `input`. Require the top-level integer `"lock_version": 5` in `mona.lock` alongside `files`. An empty manifest contains `version = 5` and `input = []`. An empty lock contains `"lock_version": 5` and `"files": {}`.

When reading either file, validate it against its schema, including the version field and the fields for each source kind. Report missing, non-integer, or incorrect version values, unknown keys, and missing required fields as schema errors and exit unsuccessfully before transferring data or writing files. Reject earlier formats explicitly.

Hash the bytes that the analysis opens, including the compression wrapper for a `.gz` file. The source tells a new checkout how to obtain that file. These two project files and the data at the declared paths supply all persistent state. A researcher can lock files placed by hand and verify files copied from another machine.

## Sources

| Source kind | One source describes |
| --- | --- |
| `local` | A separately supplied file at `out`. The researcher places it there. The source needs only its kind. |
| `url` | A single file at a shareable HTTP, HTTPS, or FTP `url`, optionally with an expected transfer `checksum` in `md5:<hex>` or `sha256:<hex>` form. |
| `reads` | One `archive`, `run`, `distribution`, and exact `member` filename. Each mate and any unpaired file has its own entry. ENA supports `ena_fastq`, `submitted`, and `sra`. NCBI supports `submitted` and `sra`. Submitted distributions can include FASTQ or BAM. |
| `reference` | One member of one versioned distribution from RefSeq, GenBank, Ensembl, or GENCODE. The source identifies the `provider`, the exact `member`, and the versioned fields below. |

| Reference `provider` | Fields besides `kind`, `provider`, and `member` |
| --- | --- |
| `gencode` | `release`, such as `"46"` or `"M36"`. |
| `ensembl` | For a numbered release, `release`, `species`, and `assembly`. For an integrated release, calendar `release`, the versioned assembly accession in `assembly`, `annotation_provider`, and `build`. |
| `ncbi_refseq` or `ncbi_genbank` | A versioned accession in `assembly` (`GCF_` for RefSeq, `GCA_` for GenBank). Include `annotation` when it selects a specific annotation distribution. |

Normalize sources the same way during registration, manifest parsing, lock serialization, and source comparison, including lowercase checksum hex. Persist archive member names literally, including any directories needed to identify the file within its distribution. Do not store search expressions, display labels, or resolved transfer URLs. Only `kind = "url"` accepts a `url` field. Reference sources reject `distribution` even when the label agrees with the structured fields. For example, GENCODE release 46 has one writable release field.

```toml
version = 5

[[input]]
out = "refs/annotation.gtf.gz"

[input.source]
kind = "reference"
provider = "gencode"
release = "46"
member = "gencode.v46.annotation.gtf.gz"
```

## Commands

| Command | Behavior |
| --- | --- |
| `mona add [--dry-run] [--replace] KIND …` | Resolve the requested selection and write one concrete `[[input]]` per file to `mona.toml` unless previewing the change. |
| `mona fetch [OUT ...]` | Obtain missing files from their manifest recipes without reading or writing the lock. |
| `mona restore [OUT ...]` | Require matching manifest entries and lock records for the full project or the requested paths before transferring data. Verify every selected file against the lock. |
| `mona lock` | Read each declared `out`, measure its byte size and SHA-256, and write the complete snapshot with its declared sources. All inputs to this operation are local. |
| `mona lock OUT ...` | Measure only the named declarations and update their records, carrying all unselected records forward. |
| `mona lock --prune` | Drop records whose paths are no longer declared without opening dataset files. |
| `mona status [--check] [OUT ...]` | Compare the manifest and lock offline without opening dataset files. |
| `mona check [OUT ...]` | Read the lock and verify its files offline. Report the result for each path. Return success only when every selected file matches. |

Use `mona [--project DIR] COMMAND …`. An explicit root skips parent discovery and determines where to resolve each `out`, including paths supplied to `add local`. Otherwise, `init` uses the current directory and project commands discover the nearest applicable project. If `add` starts a project, write its manifest in the explicit root or current directory.

Use `mona search reference [QUERY] [FILTERS]` to search reference catalogs and `mona search reads ACCESSION [--distribution VALUE]` to list the exact files in a reads distribution. Report an unavailable distribution in the table and archive request failures or malformed responses as errors.

Deduplicate exact project-relative `OUT` operands. Validate the entire explicit selection before opening datasets, resolving locations, transferring bytes, or writing project metadata. For `fetch`, selective `lock`, and selective `restore`, use manifest paths. For `check`, use lock paths alone. For `status`, use the union of manifest and lock paths, or just the manifest if there is no lock. Reject any operand outside the command's input set with exit `2`.

`fetch` and `restore` accept a positive `--jobs N`, defaulting to `4`. Write machine-readable tables to stdout and path-specific diagnostics to stderr. Use exit `1` for data, consistency, or transfer failures, `2` for invalid arguments, missing required project files, schema errors, or unknown paths, and `130` for interruption. Version 0.6 retires `install`, `--from-manifest`, `--verify-source`, `--only`, `--name`, and the reads spelling `--format`.

### Expand a request when adding files

An author may pass several local paths, a GEO, ENA, or SRA accession covering several runs, or reference selectors covering several distribution members to `add`. For public archives, `add` resolves metadata, enumerates the exact members in the requested distribution or reference selection, and writes a source and a complete `out` for each. For local paths, each supplied project-relative filename becomes its own `out`. Registration reads archive metadata without downloading or hashing dataset files.

For example, `mona add reads SRR1039508` writes separate entries for `SRR1039508_1.fastq.gz` and `SRR1039508_2.fastq.gz`. A generated destination can incorporate a run or distribution directory. The complete filename is written literally in each entry. Later `fetch`, `lock`, and `restore` use those entries even if more files appear in the upstream study. Looking up a transfer URL for an already named member during fetching or restoration keeps the selection fixed.

Reads default to `ena_fastq` and accept `--distribution` to select another distribution. Reference registration selects one versioned distribution and accepts `--format` to filter its member formats and `--file` to select members. A direct URL accepts `--checksum ALGORITHM:HEX`. Remote registration accepts either `--out PATH` for a single file or `--out-dir DIR` to retain member paths under a directory. With `--out-dir`, place reads at `DIR/RUN/MEMBER`.

Validate the entire batch before writing the manifest. An identical existing entry is reusable. A different source proposed for an occupied `out` is a conflict and leaves the manifest intact. To change the source of an existing input, edit its `source` while retaining its `out`.

`mona add --replace KIND …` permits changing the source at the same `out`, leaving the data and lock intact. `--dry-run` resolves the same metadata, computes the same paths, and applies the same conflict checks, but only reports the proposed entries and replacements. It writes no project or data files, even when normal registration would start a project. Combine it with `--replace` to preview a source change.

### Fetching and restoration by output path

| Manifest and lock | `mona status` | `mona restore` within the requested scope |
| --- | --- | --- |
| Same `out` and same source | `locked` | Restore the locked file and verify its size and SHA-256. |
| Declared `out` has no lock record | `unlocked` | Report that this input has no locked digest and exit `1`. |
| Same `out` but different source | `source-changed` | Report the path and changed source fields and exit `1`. |
| Locked `out` has been removed from the manifest | `removed` | Report the removed path and exit `1` in a full restore. Report an undeclared operand and exit `2` in a selective restore. |

Compare source field values, including any declared transfer checksum, independently of comments, TOML entry or key order, or inline versus expanded tables. Compare `out` and direct URL spelling literally. A moved mirror does not change an archive source. `status` reports `out` and `status` in path order. Without operands, report every path in either project file. With no lock, every declaration is `unlocked`. Ordinary `status` succeeds after reporting differences. `status --check` exits `1` if the lock is missing or any selected path differs.

Require both project files for `restore`. With no operands, compare the full union of manifest and lock paths. With explicit operands, validate every path against the manifest first, then compare only those paths. Finish checking the entire requested scope before looking up transfer locations, requesting data, scheduling transfers, or placing files.

Reuse an existing file that matches its locked size and digest. For a missing remote file, retrieve it into a temporary file and verify its size and SHA-256 before placing it at its final path. For a missing local file, report the path the researcher must supply. Report a conflict if an existing file differs from the lock. A failed verification preserves the existing destination and the lock.

When fetching from a recipe, report existing files as present without opening them to hash them and obtain missing remote files from that recipe. Without operands, use every declaration. Honor a checksum explicitly supplied for a direct URL in the transfer stream before placement. For a missing local file, report the path the researcher must supply. Validate destination collisions against the other project inputs before placement. The researcher can also supply all files directly and proceed to `mona lock`.

For `fetch` and `restore`, use a direct URL as written. If it fails, do not search a catalog for a substitute. Resolve archive locations only when a transfer is needed and only for the exact member in the declared archive, run, and reads distribution or the declared provider and reference version. A moved mirror can supply that member. An unavailable or ambiguous member is an error. Publish atomically per file. A transfer or integrity failure discards the incomplete download and preserves existing files and both project files. Files already published successfully can be reused on retry.

### Locking and checking

Measure each selected file in place. If a declaration lacks a concrete source or a valid destination, destinations collide, or a selected file is missing or unreadable, report the affected path and preserve the previous lock. Check any declared URL checksum, even for a file placed by hand. Compute MD5 in the same read as SHA-256 when needed. A mismatch reports the path, algorithm, expected digest, and measured digest. Write the lock atomically after all measurements and checksum comparisons succeed. On failure, preserve the previous lock byte for byte or create none if it was absent. Serialize records in `out` order so reordering identical entries produces identical lock bytes. Use fixed record and source field order. Exclude timestamps, machine paths, host metadata, and temporary transfer locations.

- `mona lock` starts from an empty record set and measures all declared files. The old lock is only the destination of the atomic replacement. No separate prune is required to remove records for undeclared paths.
- `mona lock OUT ...` starts from the existing lock or an empty set. Measure only the selected declarations and update their entire records. Keep every unselected record with its old source, size, and SHA-256, including records for paths no longer declared. Unselected data files may be absent.
- `mona lock --prune` accepts no path operands. Use the manifest and lock alone to remove the records for paths no longer declared in one atomic write. Preserve every surviving record, even if its declared source has changed. Open no data files. If there are no records to remove or no lock exists, do not create or rewrite the lock.

None of these forms removes a data file.

During an offline check, report `ok`, `missing`, `unreadable`, or `mismatch` per path. The `sha256` column reports the expected digest from the lock. A missing or invalid lock is an error. The check reads only the lock and the selected files. Without operands, check every lock record. A checkout with only a format-5 lock and the data works without a manifest.

### Verify a published source in a fresh checkout

Commit the two updated project files together locally. In a fresh checkout of that revision, run `mona restore OUT ...` for the published paths. Start without those data files so that restore downloads them and verifies the locked size and SHA-256. A matching destination already on disk would be reused without contacting the source. Share the revision after the restore succeeds.

## Authoring and reuse

1. The author declares inputs with `mona add` or edits `mona.toml` directly.
2. The author runs `mona fetch` if files need to be placed. Once the analysis inputs are in place, the author runs `mona lock` and commits both project files with the analysis revision.
3. In a new checkout, another researcher supplies any private local files and runs `mona restore`. A later `mona check` verifies the restored inputs offline.

For example, `mona add local fastq/sample_R1.fastq.gz fastq/sample_R2.fastq.gz` writes two independent entries.

```toml
version = 5

[[input]]
out = "fastq/sample_R1.fastq.gz"
source = { kind = "local" }

[[input]]
out = "fastq/sample_R2.fastq.gz"
source = { kind = "local" }
```

To switch to public reads, an editor or tool changes the two source fields. This example uses run `SRR1039508`.

```toml
version = 5

[[input]]
out = "fastq/sample_R1.fastq.gz"
source = { kind = "reads", archive = "ena", run = "SRR1039508", distribution = "ena_fastq", member = "SRR1039508_1.fastq.gz" }

[[input]]
out = "fastq/sample_R2.fastq.gz"
source = { kind = "reads", archive = "ena", run = "SRR1039508", distribution = "ena_fastq", member = "SRR1039508_2.fastq.gz" }
```

With the original files in place, the author records their sizes and digests and tests both public sources before sharing.

```sh
mona lock fastq/sample_R1.fastq.gz fastq/sample_R2.fastq.gz
```

Commit the updated project files locally and restore both paths in the fresh `published-reads-reader` checkout. [Verify both mates in a new checkout](../docs/guides/sequencing-reads.md#keep-the-paths-your-analysis-already-uses)

If ENA serves a recompressed R2, restore reports a mismatch for `fastq/sample_R2.fastq.gz`. The original files remain available to the analysis. Once both remote files match, a fresh checkout can restore them to the same paths with ordinary `mona restore`.
