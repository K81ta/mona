# Look up CLI commands

Search from any directory. For `add`, `lock`, and `install`, mona uses the nearest parent directory containing `mona.toml`, including the current directory. Paths are relative to that directory. `mona check` uses the nearest directory containing either project file and requires a lock in that directory. It works in a directory with only `mona.lock`. Append `--help` to a command or subcommand to list its arguments.

Use `mona --version` or `mona -V` to print the installed version.

## Initialize a project

```text
mona init
```

Create an empty `mona.toml` in the current directory. You can skip this step when starting with `mona add`. Manage Git and ignore rules separately.

```toml
version = 4
input = []
```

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

## Register files

```text
mona add reference [reference filters] [--file GLOB]... [--out PATH | --out-dir DIR]
mona add reads ACCESSION [--format FORMAT] [--out PATH | --out-dir DIR]
mona add url URL [--checksum DIGEST] [--out PATH | --out-dir DIR]
mona add local PATH [PATH ...]
```

Registration writes one concrete declaration per file to `mona.toml`. If no manifest exists in the current directory or a parent directory, mona creates it in the current directory. It can read remote metadata but does not download dataset files or write a lock.

| Source | How mona selects files |
| --- | --- |
| Reference | Identify one distribution. Each `--file` must match a member. Overlapping patterns select a file once. Omit `--file` to select all members matching the other filters. |
| Reads | Expand an accession to public runs. Every selected run must offer the chosen format. Register every member of that format. |
| URL | Declare one shareable HTTP, HTTPS, or FTP URL. Optionally supply `md5:<32 hex digits>` or `sha256:<64 hex digits>` as the expected digest for installation from the recipe. |
| Local | Declare one or more explicit project-relative paths. Registration leaves the files at their original paths and does not read their contents. |

Use `--out` for one exact remote filename. Use `--out-dir` to set the base directory for the selection, retaining member paths for references, `<run>/<member>` paths for reads, or the basename for a URL. The default base is `data/<provider>` for a reference, `data/<accession>` for a set of reads, or `data` for a URL. If a URL has no usable filename, mona uses `download` as its basename. For a single run accession with default placement, mona writes directly to `data/<run>/<member>`. Use `--out-dir .` for the project root. Remote add commands also accept `--name` to use `data/<name>` as the default base directory. The project files identify entries only by their completed output paths. [Choose a placement](manifest.md#placement)

Repeating an identical entry reuses it. If a different source uses the same path, mona reports the conflict and leaves the manifest unchanged. To revise a source, edit the manifest and follow the [input update steps](../guides/update-inputs.md).

## Lock files

```text
mona lock
```

Measure the byte size and SHA-256 of every declared output at its existing path. This command reads no remote data. It writes the complete lock after all measurements succeed, including any newly declared files and omitting paths no longer declared. If a measurement or validation fails, the previous lock stays intact. [Read the lock format](lockfile.md)

## Install files

```text
mona install [--only OUT]... [--jobs N]
mona install --from-manifest OUT [--jobs N]
mona install --verify-source [--only OUT]... [--jobs N]
```

Repeat `--only OUT` to select several output paths. Each path is exactly the `out` from the manifest, relative to the project directory. Without `--only`, installation selects every input. The default limit is four concurrent downloads. Use `--jobs N` to change it.

### Restore locked files and obtain new files

Ordinary installation reads both project files when a lock exists. It compares the declared and recorded source fields by value, ignoring TOML key order and comments.

| Manifest and lock | What `mona install` does |
| --- | --- |
| Same path and source | Reuse a matching file or download the missing remote file and verify its size and SHA-256 before placing it. |
| Manifest entry with no matching lock record | Report that the path has no locked digest and use the recipe for a missing file. Retain other files' lock checks. |
| Same path, different source | Report the path and changed source fields and exit before transferring files. |
| Path only in the lock | Report the removed path and exit before transferring files. Run `mona lock` to remove the outdated record. |

If an existing locked file differs, mona reports a conflict and leaves it in place. For any missing local file, mona reports the path where you must supply it. Installation leaves both project files unchanged.

### Obtain a file after editing its recipe

Use `mona install --from-manifest OUT` for one path whose edited recipe needs to supply a missing file before you lock again. This mode uses the named manifest recipe without consulting the prior lock. If a file already exists at the path, mona uses it in place. For a URL with a declared checksum, recipe installation verifies that checksum against either the existing file or the fetched bytes. Move it aside first if you want the recipe to supply a replacement. Run `mona lock` separately once the intended bytes are in place. [Update an existing input](../guides/update-inputs.md)

### Verify a published source

```sh
mona install --verify-source --only refs/mt.fa.gz
```

Test that another checkout can retrieve the locked bytes. mona downloads each selected remote file through the same transfer path used for restoration, measures its size and SHA-256, then discards the transfer. It leaves existing data and both project files unchanged.

Include only remote entries with matching manifest and lock sources. A selected local, unlocked, or stale entry fails the command. A transfer failure or a mismatch also fails the command. On a mismatch, mona reports the path and the expected and measured values.

## Check files offline { #verify-offline }

```text
mona check [--only OUT]...
```

Read the lock and check the selected files without network access. This command reads no manifest. Repeat `--only OUT` to check a subset of locked paths.

<div class="mona-tsv" role="region" aria-label="Offline verification columns" tabindex="0" markdown="block">

```text
out	status	sha256
```

</div>

| Status | Meaning |
| --- | --- |
| `ok` | The file matches the locked size and SHA-256. |
| `missing` | The file is absent. |
| `unreadable` | mona cannot read the file. |
| `mismatch` | The file differs from the locked size or SHA-256. |

The `sha256` column prints the expected digest from the lock.

| Exit | Meaning |
| --- | --- |
| `0` | Every selected file matches. |
| `1` | A selected file is missing, unreadable, or differs from the lock. |
| `2` | Invalid usage, missing or invalid lock, or an unknown `--only` path. |
| `130` | The user interrupted the command. |

For online commands, exit 1 also covers transfer and other I/O failures. Read diagnostics on stderr. [Restore and verify a checkout](../quickstart/restore.md#verify-offline)

## Configure credentials { #cache-and-credentials }

Set `NCBI_API_KEY` in the environment for HTTPS requests to NCBI Datasets and Entrez E-utilities. Keep credentials out of the project files.
