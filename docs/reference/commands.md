# Look up CLI commands

Use these commands with **mona v0.4.1** and schema 3. Search from any directory. For `add`, `lock`, and `install`, mona walks up to the nearest `mona.toml`. Relative paths start in the directory containing that manifest. Append `--help` to a command or subcommand to list its arguments.

Use `mona --version` (or `mona -V`) to print the installed version.

## Initialize a project

```text
mona init [--directory DIR]
```

Create `mona.toml` in the current directory. The default remote data directory is `data`. If the manifest already exists, mona reports its path. Manage Git and ignore rules separately.

## Search public data

```text
mona search reference [QUERY] [reference filters] [--file GLOB]...
mona search reads ACCESSION [--format FORMAT]
```

**Search references.** Combine a catalog query with any of these filters. The same named filters apply to `add reference`.

| Filter | Selection |
| --- | --- |
| `--provider` | `ncbi_refseq`, `ncbi_genbank`, `ensembl`, or `gencode` |
| `--assembly` | A versioned assembly accession or provider assembly name |
| `--species`, `--taxon` | A provider-recognized name or positive NCBI taxonomy ID |
| `--release`, `--annotation` | The provider's release or annotation identifier |
| `--format` | A format such as `fasta`, `gtf`, or `gff3` |
| `--file GLOB` | A case-sensitive pattern for a distribution member. Quote it in the shell. Repeat for several patterns. |

Read the TSV columns in order. Copy a row's `file` value into `add reference --file`. An empty result prints the header and exits 0. [Select a chromosome from the search table](../guides/reference-data.md#ensembl-chromosome)

<div class="mona-tsv" role="region" aria-label="Reference search columns" tabindex="0" markdown="block">

```text
provider	species	taxon	assembly	release	annotation	format	file
```

</div>

**Search reads.** Supply one complete accession and one distribution format. The default is `ena_fastq`. Other formats are `submitted` and `sra`. Each available file has an `ok` row. A run missing the requested format has an `unavailable` row. The search can report unavailable runs and exit 0. An accession with no identifiable public runs exits 2. [Look up accession prefixes](supported-data.md#read-formats)

<div class="mona-tsv" role="region" aria-label="Sequencing read search columns" tabindex="0" markdown="block">

```text
accession	run	experiment	sample	geo_sample	archive	format	file	size_bytes	checksum	status
```

</div>

Search writes TSV to stdout and diagnostics to stderr. An empty cell indicates missing metadata.

## Register a dataset

```text
mona add reference --name NAME [reference filters] [--file GLOB]... [--out PATH | --out-dir DIR]
mona add reads ACCESSION --name NAME [--format FORMAT] [--out PATH | --out-dir DIR]
mona add url URL --name NAME [--checksum DIGEST] [--out PATH | --out-dir DIR]
mona add local PATH [PATH ...] --name NAME
```

Choose a unique name across all four categories. Registration writes the declaration to `mona.toml` and the concrete selection to `mona.lock`.

| Register | How the selection is made |
| --- | --- |
| Reference | Identify one distribution. Each `--file` must match a member. Overlapping patterns select a file once. Omit `--file` to select all members matching the remaining filters. |
| Reads | Expand one accession to public runs. Every selected run must offer the chosen format. Register all members of that format. |
| URL | Resolve one shareable HTTP, HTTPS, or FTP URL. Optionally supply `md5:<32 hex digits>` or `sha256:<64 hex digits>` for the distributed bytes. Remote registration uses metadata. |
| Local | Supply one or more explicit project-relative paths. mona reads each file in place and records its size and SHA-256. |

For one exact filename, use `--out`. For a directory that keeps the archive member layout, use `--out-dir`. Local inputs stay at their declared paths. [Choose a placement](manifest.md#placement)

Repeating an identical declaration in a consistent project prints the existing summary. Reusing a name with a different declaration exits 2 and lists the differing fields. Edit the manifest and refresh that name. An empty project can create its first lock through `add`. Reconcile pending manifest edits before registering another dataset.

## Resolve or refresh a lock

```text
mona lock [--refresh NAME]...
```

| Change to the manifest | Action |
| --- | --- |
| Create a missing lock, add declarations, or remove declarations | Run `mona lock`. It reuses unchanged entries and removes obsolete entries from the lock. Previously installed files stay on disk. |
| Edit an existing declaration | Run `mona lock --refresh NAME`. Ordinary locking reports the changed fields and exits 2. |
| Re-query a study, annotation, or URL, or remeasure a local file | Run `mona lock --refresh NAME` for each previously locked name. Repeat the option in one invocation to refresh several. |
| Change the default directory | Refresh all retained inputs that rely on default placement together. Remove any obsolete input using the old default before changing it. If all retained inputs have explicit placement, ordinary locking can adopt the new default. |

A named refresh updates only the selected names. Other pending edits, additions, and removals still need reconciliation before installation, including for an installation using `--only`. A reference refresh can retain a known digest for the same member when metadata still matches. A direct URL refresh adopts the current declared or published digest. A local refresh measures the files again. Review the diff before acquisition. [Update a locked input](../guides/update-inputs.md#refresh-an-input)

### Read registration and lock summaries { #lock-summary }

`add` reports the requested dataset. `lock` reports each dataset. Both write UTF-8 TSV with these columns.

<div class="mona-tsv" role="region" aria-label="Registration and lock summary columns" tabindex="0" markdown="block">

```text
name	runs	files	known_bytes	unknown_size_files	unpinned_files	destination
```

</div>

`runs` counts distinct sequencing runs and is empty for other inputs. `files` counts selected files. `known_bytes` sums reported sizes. `unknown_size_files` counts members with no exact size. Share the lock when `unpinned_files` is zero for every dataset. `destination` gives the file for `out` or a single local input, the dataset directory for other remote inputs, and an empty field for a group of local files. Enumerate exact paths from `datasets[NAME].files[].path`.

## Install files

```text
mona install [--only NAME]... [--jobs N]
mona install --pin [--only NAME]... [--jobs N]
mona install --check [--only NAME]...
```

All modes validate the complete manifest, lock, and placements first. Repeat `--only NAME` to select several datasets. Other files' contents stay outside that operation. Online transfers accept `--jobs N` with a default of four. Offline verification accepts `--only`.

| Task | Command and effect |
| --- | --- |
| Restore a recorded selection | `mona install` requires a content digest for every selected file. It fetches missing remote files, reuses matching files, and verifies local ones in place. An unpinned selection exits 2 before transfer. |
| Pin missing digests | `mona install --pin` verifies available size and BSD sums, then records SHA-256 after a complete source transfer. It verifies already-pinned files against their existing digests. |
| Verify installed bytes | `mona install --check` reads local paths and prints a status row per file. |

An existing destination with different bytes stays in place. Move it aside before restoring the locked copy. After partial failure, retry the command to reuse verified downloads and committed digests. Incomplete transfers with a known digest can resume. First acquisitions restart incomplete transfers from the source.

### Verify offline

Run `mona install --check` from a checkout with its matching project files. This read-only operation works offline without aria2. Read one row per selected file in this order.

<div class="mona-tsv" role="region" aria-label="Offline verification columns" tabindex="0" markdown="block">

```text
name	path	status	checksum
```

</div>

| Status | Meaning |
| --- | --- |
| `ok` | The file matches the locked content digest. |
| `missing` | The path has no file. |
| `unreadable` | mona cannot read the file. |
| `unpinned` | The file is readable and its lock record lacks a content digest. |
| `mismatch` | The file differs from the locked digest. |

The `checksum` column prints the expected digest, or an empty field if the lock contains none. Use the exit status when running a workflow.

| Exit | Meaning for the offline check |
| --- | --- |
| `0` | Every selected file reports `ok`. |
| `1` | At least one selected file reports another status, or an I/O failure prevents the check. |
| `2` | Invalid usage, manifest, lock, or selection. This includes a stale lock and an unknown `--only` name. |
| `130` | The user interrupted the command. |

For online commands, exit 1 also covers transfer, publication, and upstream data failures. Read diagnostics on stderr. [Restore and verify a checkout](../quickstart/restore.md#verify-offline)

## Configure the metadata cache and credentials { #cache-and-credentials }

Search and resolution cache public metadata under `~/.cache/mona`. Set `MONA_CACHE_DIR` to choose a different location. Successful responses can be reused for 24 hours and 404 or 410 responses for five minutes. A named refresh queries the source again. Supply `NCBI_API_KEY` for HTTPS requests to NCBI Datasets and Entrez E-utilities. Keep credentials in the environment.
