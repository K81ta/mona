# Look up CLI commands

Run `mona --version` or `mona -V` to print the installed version on stdout. Run `mona --help` for the command list, or use `-h` or `--help` after any command or subcommand for its arguments.

Search from any directory. For `add`, `lock`, and `install`, mona uses the nearest directory containing `mona.toml`, starting in the current directory and moving up. For `check`, it uses the nearest directory containing either project file and requires `mona.lock` there. A lock-only checkout can use `check`. All input paths are relative to the project directory.

## Initialize a project

```text
mona init
```

Create an empty `mona.toml` in the current directory, with `version = 4` and `input = []`. An existing manifest stays unchanged. The command reports creation or reuse on stderr and writes nothing to stdout. Running `mona add` without an existing project can also create the manifest.

## Search public data

```text
mona search reference [QUERY] [reference filters] [--file GLOB]...
mona search reads ACCESSION [--format FORMAT]
```

### Search references

Combine an optional catalog query with the following named filters. The same filters apply to `add reference`, which has no positional query.

| Option | Selection |
| --- | --- |
| `--provider PROVIDER` | `ncbi_refseq`, `ncbi_genbank`, `ensembl`, or `gencode`. Omit to search across providers. |
| `--assembly ASSEMBLY` | Assembly accession or provider assembly name. |
| `--species SPECIES` | Provider-recognized species name. |
| `--taxon TAXON` | Positive integer NCBI taxonomy ID. |
| `--release RELEASE` | Provider release identifier. |
| `--annotation ANNOTATION` | Provider annotation identifier. |
| `--format FORMAT` | File format, such as `fasta`, `gtf`, or `gff3`. |
| `--file GLOB` | Case-sensitive pattern for a distribution member. Quote it in the shell. Repeat to match several patterns. |

Copy the `file` cell of a row into `add reference --file`. An empty result writes the TSV header and exits `0`. [Select a chromosome from the search table](../guides/reference-data.md#get-a-chromosome-from-an-ensembl-release)

<div class="mona-tsv" role="region" aria-label="Reference search columns" tabindex="0" markdown="block">

```text
provider	species	taxon	assembly	release	annotation	format	file
```

</div>

### Search reads

Supply one complete accession. `--format` accepts `ena_fastq` (default), `submitted`, or `sra`. Each available file has an `ok` row. A run missing the chosen format has an `unavailable` row. Search can report unavailable runs and still exit `0`. An accession with no identifiable public runs exits `2`. The `size_bytes` and `checksum` cells, when present, come from archive metadata rather than a measurement by mona. [Accession prefixes and formats](supported-data.md#choose-a-sequencing-read-distribution)

<div class="mona-tsv" role="region" aria-label="Sequencing read search columns" tabindex="0" markdown="block">

```text
accession	run	experiment	sample	geo_sample	archive	format	file	size_bytes	checksum	status
```

</div>

## Register files

```text
mona add reference [reference filters] [--file GLOB]... [--name NAME] [--out PATH | --out-dir DIR]
mona add reads ACCESSION [--format FORMAT] [--name NAME] [--out PATH | --out-dir DIR]
mona add url URL [--checksum DIGEST] [--name NAME] [--out PATH | --out-dir DIR]
mona add local PATH [PATH ...]
```

Write one concrete declaration per file to `mona.toml`. If no manifest exists in the current directory or its parents, mona creates one in the current directory. Registration may read archive metadata. It does not download dataset files or write a lock.

| Source | What to register |
| --- | --- |
| Reference | Select one distribution with the [reference filters](#search-references). Each `--file` must match a member. Overlapping patterns include a file once. Without `--file`, mona registers all members that match the other filters. |
| Reads | Expand one accession into public runs and register every member of the selected format. Every selected run must offer that format. `--format` accepts `ena_fastq` (default), `submitted`, or `sra`. |
| URL | Declare one shareable HTTP, HTTPS, or FTP URL. Use `--checksum md5:<32 hex digits>` or `--checksum sha256:<64 hex digits>` for an expected recipe digest. |
| Local | Give one or more explicit project-relative paths. Registration does not read the files' contents. |

An identical entry is reusable. If an occupied path has a different source, mona reports the changed fields and leaves the manifest unchanged. Edit the manifest to revise that input. [Working on a project](../guides/update-inputs.md)

### Choose destinations for remote files

| Option | Effect |
| --- | --- |
| `--out PATH` | Set the complete output filename. The selection must contain exactly one file. Cannot be combined with `--out-dir`. |
| `--out-dir DIR` | Set a project-relative base directory. Use `.` for the project root. References keep their distribution-relative member paths, reads use `<run>/<member>`, and URLs use the basename. |
| `--name NAME` | Use `data/<name>` as the default base. Give one path component. Reads use `<run>/<member>` under this base. An explicit `--out` or `--out-dir` takes precedence. |

With no placement options, a reference uses `data/<provider>/<member>`, and a URL uses `data/<basename>`. If its URL has no usable basename, mona uses `download`. Reads use `data/<accession>/<run>/<member>` for a study or other accession that expands to runs. If the accession names the run itself, the output is `data/<run>/<member>`.

`add local` takes no placement options. Every declaration is identified by its complete `out`, regardless of how you chose it. [Project path rules](manifest.md#choose-project-relative-paths)

## Lock files

```text
mona lock
```

Measure the sizes and SHA-256 digests of all declared inputs on disk without using the network. When every measurement succeeds, write the complete `mona.lock`, including new declarations and omitting paths that are no longer declared. A failed measurement or validation leaves the previous lock unchanged. [Lock record schema](manifest.md#read-file-records-in-monalock)

## Install files

```text
mona install [--only OUT]... [--jobs N]
mona install --from-manifest OUT [--jobs N]
mona install --verify-source [--only OUT]... [--jobs N]
```

`--only OUT` selects the exact `out` from the manifest and can be repeated. Without it, ordinary installation and source verification select all declarations. `--jobs N` sets the limit on concurrent transfers, a positive integer with a default of four. `--from-manifest` takes exactly one path and cannot be combined with `--only` or `--verify-source`.

### Restore locked files and obtain new files

Ordinary installation checks the entire lock, when present, against the manifest. It stops before transferring files if any recorded source has changed or any locked path was removed, even when `--only` excludes that path. [Source comparison rules](manifest.md#compare-declared-and-locked-sources)

| Manifest and lock | What `mona install` does |
| --- | --- |
| Same path and source | Reuse a file that matches, or download a missing remote file and verify its size and SHA-256 before placing it. |
| Manifest entry with no lock record | Report that the path has no locked digest. Reuse an existing file or obtain a missing file from the recipe. Matching lock records for other paths still apply. |
| Same path, different source | Name the path and the changed source fields, then stop. |
| Path only in the lock | Name the removed path, then stop. Run `mona lock` to drop the outdated record. |

If an existing locked file differs, mona reports the conflict and leaves the file in place. It reports where to supply missing `local` files. Installation leaves both project files unchanged.

### Obtain a file after editing its recipe

Use `mona install --from-manifest OUT` when an edited recipe should supply one missing file before you lock again. This mode uses the selected manifest recipe without reading the lock. If a file already exists at the output path, mona reuses it. For a recipe with a declared URL checksum, mona verifies the downloaded bytes or the existing file against that checksum. Move the existing file aside first if you want the recipe to supply a replacement. Run `mona lock` once the intended files are in place. [Update an existing input](../guides/update-inputs.md#fetch-different-bytes-for-the-next-revision)

### Verify a published source

```sh
mona install --verify-source --only refs/mt.fa.gz
```

Test that a source returns the locked bytes. mona retrieves each selected remote file through the same transfer path as a restore, measures its size and SHA-256, and discards the bytes. It leaves installed data and both project files unchanged.

Every selected path must have a remote source and a matching lock record. A selected local, unlocked, or stale entry causes failure. Without `--only`, those rules apply to every declaration. A failed transfer or digest mismatch also fails the command. A mismatch reports the path and the expected and measured values.

## Check files offline

```text
mona check [--only OUT]...
```

Read the lock and verify the selected files without reading the manifest or using the network. Repeat `--only OUT` to select a subset of locked paths. Without it, mona checks all recorded paths.

| Status | Meaning |
| --- | --- |
| `ok` | The file matches the locked size and SHA-256. |
| `missing` | The file is absent. |
| `unreadable` | mona cannot read the file as a valid project input. |
| `mismatch` | The size or SHA-256 differs from the lock. |

The `sha256` column prints the expected digest from the lock, including when the file is missing or differs. Exit `0` covers only the selected lock records. A declaration that has never been locked is outside that check. [Reproduce a checkout](../quickstart/restore.md#verify-the-checkout-offline)

## Read command output

mona writes data tables as UTF-8 TSV on stdout. Every table includes a header, even if there are no rows. Empty cells indicate absent values. Within cells, mona escapes a backslash, tab, carriage return, and newline as `\\`, `\t`, `\r`, and `\n`, respectively. Diagnostics go to stderr.

| Command | Stdout |
| --- | --- |
| `mona --version` or `mona -V` | One line with the installed version. |
| `--help` or `-h` | Help for the command or subcommand. |
| `mona init` | No output. |
| `mona search reference` | `provider`, `species`, `taxon`, `assembly`, `release`, `annotation`, `format`, `file`. |
| `mona search reads` | `accession`, `run`, `experiment`, `sample`, `geo_sample`, `archive`, `format`, `file`, `size_bytes`, `checksum`, `status`. |
| `mona add` | `out` for each registered or reused path. |
| `mona install` | No output in any mode. |
| `mona lock` | `out`, `size_bytes`, `sha256`, in path order. |
| `mona check` | `out`, `status`, `sha256`, in path order. |

### Interpret exit codes

`0` means success. Invalid arguments exit `2`, including unsupported options and invalid option combinations. Interrupting a command exits `130`.

| Command | Exit `1` examples | Exit `2` examples beyond argument errors |
| --- | --- | --- |
| `init` | Cannot create the manifest. | — |
| `search` | Archive request or metadata failure. | No public runs found for a reads accession. |
| `add` | Archive request or manifest write failure. | Invalid manifest, no matching files, multiple reference distributions, or conflicting output path. |
| `install` | Stale lock, missing local input, retrieval failure, or byte mismatch. | Missing manifest, invalid project file, or unknown output path. |
| `lock` | Missing or unreadable input, or inability to write the lock. | Missing or invalid manifest. |
| `check` | A selected file is missing, unreadable, or differs from the lock. | Missing or invalid lock, or unknown locked path. |

## Configure credentials

Set `NCBI_API_KEY` in the environment for HTTPS requests to NCBI Datasets and Entrez E-utilities. Keep credentials out of project files.
