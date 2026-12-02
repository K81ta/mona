---
title: Product specification
---

# Product specification

Given the same Git revision of an analysis project, another researcher can use the same declared inputs, with the same bytes at the same project-relative paths, in a separate checkout. One `mona.toml` declares public archive datasets, direct URL downloads, and unpublished local files. The matching `mona.lock` records the normalized declaration for each named input and the concrete file selection it resolved to. Git tracks the analysis code and the two project files. Archive providers and external storage retain the data itself.

This page defines the v1.0.0 product and the compatibility contract planned for v1.x. The public formats described here use schema version `3`, independent of the mona package version.

## What mona does

| mona | External services, tools, and researchers |
| --- | --- |
| Search supported archives and resolve declared identifiers, versions, formats, and file selectors. Report the source, files, destination, and known sizes before acquisition. | Decide which experimental groups and dependencies to declare and whether a reference and an annotation are biologically compatible. |
| Record selected files and expected digests. Restore the original distribution bytes, including compression. Verify separately supplied local files in place. | Host, mirror, and back up datasets. Provide access to previously locked bytes. |
| Give downstream workflows the project-relative paths and provenance of locked inputs. | Decompress or convert files, build indexes, parse or join supplementary tables, generate pipeline-specific sample sheets or configuration, run analyses, and version analysis results. |

mona does not scan analysis code for undeclared inputs or maintain a shared payload cache across projects. Package distribution and Bioconda recipe review are separate from the product specification.

## Input models

| Input model | Declaration | What mona locks |
| --- | --- | --- |
| Public archive | `reference` | Files from RefSeq, GenBank, Ensembl, or GENCODE, selected by the applicable assembly, release, annotation, format, and file selectors. |
| Public archive | `reads` | One accession and one format per input. Expand a GEO, ENA, or SRA accession to its public runs and record every member of the chosen format for each run. Archive-distributed ENA FASTQ, original submitted files, and normalized SRA are separate formats. Use separate names to select individual runs. |
| Direct URL | `url` | One file at its declared stable HTTP, HTTPS, or FTP URL, such as a GEO supplementary file, a release-specific UCSC file, or a file from a specific Zenodo record version. The declaration may include the expected MD5 or SHA-256, including a digest published separately from the URL. |
| Local files | `local` | One or more explicitly declared paths under one name, such as an R1/R2 pair. Record each file's size and SHA-256 in place without copying, scanning directories, or uploading files. |

The presence of a published digest does not determine which model applies. Dedicated archive resolvers use public APIs, metadata indexes, and distribution inventories to find files. Use a `url` declaration for a selected remote file outside those resolvers. Reads declarations accept a single accession string. Multi-accession declarations, Run Selector CSV/TSV import, and automatic sample selection are outside v1.0.0. [Supported archives and formats](https://k81ta.github.io/mona/reference/supported-data.html) · [Declaration fields](https://k81ta.github.io/mona/reference/manifest.html)

## Resolution, acquisition, and pinning

Remote resolution uses metadata only and never transfers the dataset files. A file is pinned once its lock record contains an expected MD5 or SHA-256 of the exact distributed bytes.

| What is available during resolution | Effect on the lock |
| --- | --- |
| A provider publishes a usable MD5 or SHA-256, or the researcher declares an expected digest for a URL. | Record the selected file, its expected digest, and the origin of that digest. |
| Resolution succeeds without a usable MD5 or SHA-256. | Record the selected file and its path without an expected digest. Retain the exact byte size or BSD sum when available as supplementary verification data. |
| Required metadata cannot be retrieved. | Fail resolution and preserve the previous lock. The availability of a content digest remains unknown. |

A direct URL's user-declared digest provides the expected value even if the server supplies a digest for a different algorithm. If the server publishes a conflicting digest for the same algorithm during resolution, mona reports an error without updating the lock.

On acquisition, mona verifies distributed bytes against the locked digest whenever one is present. A mismatch is an error. The expected digest and any existing destination file stay unchanged. To pin a remote file without an expected digest, run `mona install --pin`. mona transfers the entire file from the declared source, verifies any available size and BSD sum, then records the measured SHA-256. A pre-existing destination file cannot establish the first-acquisition digest. Within the same selection, already-pinned files retain their expected digests and are restored or verified as usual. If some acquisitions fail, mona retains digests for completed and verified files so another run can resume the unfinished work.

The lock distinguishes provider-published, user-declared, first-acquisition, and local-measurement digests. Plain `mona install` and `mona install --check` leave the lock byte for byte unchanged and fail if a selected file is unpinned. `--check` runs offline and reports missing, unreadable, unpinned, or mismatched files. [Digest fields](https://k81ta.github.io/mona/reference/lockfile.html#file-records) · [Installation and verification](https://k81ta.github.io/mona/reference/commands.html#install-files)

## Placement and file integrity

All project-relative paths start at the directory containing `mona.toml`. `out` selects one exact destination including the filename and requires a selection of exactly one file. `out_dir` selects a destination directory. The two settings are mutually exclusive. Without either setting, mona uses `<directory>/<name>/`, with `data` as the default `directory`.

Under the default directory or `out_dir`, references retain the distribution-relative member path, reads use `<run>/<member>`, and direct URLs use the URL basename when suitable. Local files keep their declared paths. The lock records every final project-relative path. During lock creation or updates, mona checks for collisions across all entries in the proposed lock, including those outside a named refresh. A collision preserves the previous lock. During installation, a destination file with different bytes stays untouched. [Placement rules](https://k81ta.github.io/mona/reference/manifest.html#placement)

## Deliberate updates and deterministic locks

Ordinary `mona lock` resolves new declarations, removes entries deleted from the manifest, and reuses unchanged entries. It compares normalized declarations with their locked snapshots. If an existing declaration differs, it names the input and fields and fails without writing the lock. Comments, whitespace, and TOML key order do not change a declaration. Removing a declaration does not delete files on disk.

Use `mona lock --refresh NAME` to adopt edits to an existing declaration or deliberately re-resolve it. The named input must already be in the lock and still be declared. mona queries remote metadata again or remeasures local SHA-256 values. A successful refresh replaces only the named lock entry. Other entries retain their selections and digests. Pending additions, removals, and edits to other inputs stay pending. Failure to retrieve metadata, select files, or validate destinations preserves the previous lock.

When the normalized declarations, resolved file records, and pinned values are identical, mona serializes the same lock bytes. A change in the order of provider results alone does not produce a Git diff. Plain installation uses the recorded selection. It does not pick up runs that an upstream study gains after locking. [Lock and refresh commands](https://k81ta.github.io/mona/reference/commands.html#resolve-or-refresh-a-lock)

## Handoff and downstream use

Commit a matching manifest and fully pinned lock. In a separate checkout, place any separately supplied local files at their declared paths, then run `mona install`. Without `--only`, mona installs and verifies every locked input. A missing or mismatched local file makes the command fail. To restore remote inputs before local files arrive, use `mona install --only NAME` and repeat the option for more names. Missing or mismatched unselected local files do not affect that installation. Once all files are present, `mona install --check` verifies the complete project offline.

To enumerate a variable-size selection, read `datasets[NAME].files` from the lock. The documented records associate those paths with the applicable archive member, accession, run, version, and distribution. [Reproduce a dataset](https://k81ta.github.io/mona/quickstart/restore.html) · [List the recorded paths](https://k81ta.github.io/mona/reference/lockfile.html#list-the-recorded-paths)

## v1.x schema compatibility

The public schemas specify each field's location, type, and meaning. A valid v1.0.0 manifest remains usable without edits throughout v1.x, both with its matching fully pinned lock for installation and with `mona lock --refresh NAME` for a selective update. The manifest's documented categories, selectors, formats, defaults, and path placement retain their meanings. Downstream readers can continue to use the documented lock fields for source identities and paths with the same types and meanings. Consumers should allow for documented optional fields to be absent and ignore unfamiliar fields when reading a lock from a newer version.

- [Manifest schema (`mona.toml`)](https://k81ta.github.io/mona/reference/manifest.html)
- [Lockfile schema (`mona.lock`)](https://k81ta.github.io/mona/reference/lockfile.html)
