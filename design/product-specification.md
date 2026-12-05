---
title: Product specification
---

# Product specification

An analysis project commits its code, environment definition, `mona.toml`, and `mona.lock` to Git. The data can live elsewhere. In another checkout of the same revision, a researcher runs `mona install` and uses the original analysis commands. Each declared input must be readable at the same project-relative path, with the same byte size and SHA-256.

## Project files

One manifest entry describes one file the analysis opens. Each `[[input]]` has a required `out` and a single `source`. The project-relative path in `out` includes the filename and identifies the entry across both project files. Two entries may use the same source at different destinations. Each destination must be unique, remain inside the project, and be usable as a file alongside all other declared paths.

| File | Contents | Writer |
| --- | --- | --- |
| `mona.toml` | One explicit acquisition recipe per file, including separately supplied local files. | Normally `mona add`, or an editor, script, or AI writing the same format |
| `mona.lock` | One record per `out`, containing the concrete source from the declaration, measured byte size, and measured SHA-256. | `mona lock` |

mona v0.5.0 uses format 4 for both files. Require the top-level integer `version = 4` in `mona.toml` alongside `input`. Require the top-level integer `"lock_version": 4` in `mona.lock` alongside `files`. An empty manifest contains `version = 4` and `input = []`. An empty lock contains `"lock_version": 4` and `"files": {}`.

When reading either file, validate it against its schema, including the version field and the fields for each source kind. Report missing, non-integer, or incorrect version values, unknown keys, and missing required fields as schema errors and exit unsuccessfully before transferring data or writing files.

Hash the bytes that the analysis opens, including the compression wrapper for a `.gz` file. The source tells a new checkout how to obtain that file. These two project files and the data at the declared paths supply all persistent state. A researcher can lock files placed by hand and verify files copied from another machine.

## Sources

| Source kind | One source describes |
| --- | --- |
| `local` | A separately supplied file at `out`. The researcher places it there. The source needs only its kind. |
| `url` | A single file at a stable HTTP, HTTPS, or FTP URL, optionally with an expected transfer checksum. |
| `reads` | One archive, run, distribution format, and exact member filename. Each mate and any unpaired file has its own entry. |
| `reference` | One member of one versioned distribution from RefSeq, GenBank, Ensembl, or GENCODE. The source identifies the provider, release or versioned assembly, and distribution and member as applicable. |

## Commands

| Command | Behavior |
| --- | --- |
| `mona add` | Resolve the requested selection and write one concrete `[[input]]` per file to `mona.toml`. |
| `mona install` | Match entries by `out`. Restore matching lock records, obtain newly declared files from their recipes, and report stale entries before transferring data. The only files written by installation are data files. |
| `mona lock` | Read each declared `out`, measure its byte size and SHA-256, and write the complete snapshot with its declared sources. All inputs to this operation are local. |
| `mona check` | Read the lock and verify its files offline. Report the result for each path. Return success only when every selected file matches. |

### Expand a request when adding files

An author may pass several local paths, a GEO, ENA, or SRA accession covering several runs, or reference selectors covering several distribution members to `add`. For public archives, `add` resolves metadata, enumerates the exact members in the requested format or reference selection, and writes a source and a complete `out` for each. For local paths, each supplied project-relative filename becomes its own `out`. Registration reads archive metadata without downloading dataset files.

For example, `mona add reads SRR1039508` writes separate entries for `SRR1039508_1.fastq.gz` and `SRR1039508_2.fastq.gz`. A generated destination can incorporate a run or distribution directory. The complete filename is written literally in each entry. Later `install` and `lock` use those entries even if more files appear in the upstream study. Looking up a transfer URL for an already named member during installation keeps the selection fixed.

Validate the entire batch before writing the manifest. An identical existing entry is reusable. A different source proposed for an occupied `out` is a conflict and leaves the manifest intact. To change the source of an existing input, edit its `source` while retaining its `out`.

### Installation by output path

| Manifest and lock | Ordinary `mona install` |
| --- | --- |
| Same `out` and same source | Restore the locked file and verify its size and SHA-256. |
| Declared `out` has no lock record | Use its recipe and obtain the file if missing. Report that this input has no locked digest. Other files still use their matching lock records. |
| Same `out` but different source | Report the path and changed source fields and exit unsuccessfully before placing files. |
| Locked `out` has been removed from the manifest | Report the removed path and exit unsuccessfully. Running `mona lock` drops the record and leaves the file on disk. |

Compare source field values, including any declared transfer checksum, independently of comments or TOML key order. After locking A, an author can add B and run `mona install` to verify A and place B. The next `mona lock` records both files. After editing a source, an author with the desired bytes already in place can run `mona lock` immediately. If the edited recipe needs to supply a missing file first, `mona install --from-manifest OUT` uses the manifest entry at that path and leaves the prior lock intact.

Reuse an existing file that matches its locked size and digest. For a missing remote file, retrieve the locked member and verify the bytes before placing it at its final path. For a missing local file, report the path the researcher must supply. Report a conflict if an existing file differs from the lock. A failed verification preserves the existing destination and the lock.

When installing from a recipe, use the declared paths already present and obtain missing files from that recipe. Honor a checksum explicitly supplied in the recipe. Validate destination collisions against the other project inputs before placement. The researcher can also supply all files directly and proceed to `mona lock`.

### Locking and checking

Measure each declared file in place. If a declaration lacks a concrete source or a valid destination, destinations collide, or a declared file is missing or unreadable, report the affected path and preserve the previous lock. Write the lock after all measurements succeed. Serialize records in `out` order so reordering identical entries produces identical lock bytes.

During an offline check, report `ok`, `missing`, `unreadable`, or `mismatch` per path. A missing or invalid lock is an error. The check reads only the lock and the selected files.

### Verify a published source from the author's checkout

Run `mona install --verify-source --only OUT` for a locked remote file. Repeat `--only OUT` to select several files. Require each selected path and source to match its manifest entry. Retrieve each file from its locked source through the same transfer path used for restoration, even when its destination already exists. Stream the response bytes through the byte counter and SHA-256 calculation, then discard them. Preserve the installed files and both project files.

Report success only if every selected remote file was retrieved and matched. On a mismatch, report the path and expected and measured values. Report an unavailable source as a retrieval failure. A new or stale entry requires a matching lock first. A `local` entry has no remote source to test and produces a diagnostic and an unsuccessful exit if selected.

## Authoring and reuse

1. The author declares inputs with `mona add` or edits `mona.toml` directly.
2. The author runs `mona install` if files need to be placed. Once the analysis inputs are in place, the author runs `mona lock` and commits both project files with the analysis revision.
3. In a new checkout, another researcher supplies any private local files and runs `mona install`. A later `mona check` verifies the installed inputs offline.

For example, `mona add local fastq/sample_R1.fastq.gz fastq/sample_R2.fastq.gz` writes two independent entries.

```toml
version = 4

[[input]]
out = "fastq/sample_R1.fastq.gz"
source = { kind = "local" }

[[input]]
out = "fastq/sample_R2.fastq.gz"
source = { kind = "local" }
```

To switch to public reads, an editor or tool changes the two source fields. This example uses run `SRR1039508`.

```toml
version = 4

[[input]]
out = "fastq/sample_R1.fastq.gz"
source = { kind = "reads", archive = "ena", run = "SRR1039508", format = "ena_fastq", member = "SRR1039508_1.fastq.gz" }

[[input]]
out = "fastq/sample_R2.fastq.gz"
source = { kind = "reads", archive = "ena", run = "SRR1039508", format = "ena_fastq", member = "SRR1039508_2.fastq.gz" }
```

With the original files in place, the author records their sizes and digests and tests both public sources before sharing.

```sh
mona lock
mona install --verify-source --only fastq/sample_R1.fastq.gz --only fastq/sample_R2.fastq.gz
```

If ENA serves a recompressed R2, source verification reports a mismatch for `fastq/sample_R2.fastq.gz`. The original files remain available to the analysis. Once both remote files match, a fresh checkout can restore them to the same paths with ordinary `mona install`.
