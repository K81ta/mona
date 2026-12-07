# CLI reference

`mona` declares project input files in `mona.toml` and records their byte sizes and SHA-256 digests in `mona.lock`. Commands write UTF-8 tab-separated values (TSV) to stdout and `mona: `-prefixed diagnostics or errors to stderr.

## Command overview

| Command | Purpose | Network | Data files |
| --- | --- | --- | --- |
| [`mona init`](#mona-init) | Create an empty `mona.toml` | No | None |
| [`mona search`](#mona-search) | Search reference catalogs, read archives, or Zenodo records | Yes | None |
| [`mona add`](#mona-add) | Resolve sources and write `[[input]]` entries to `mona.toml` | Remote archives (`reference`, `reads`, `zenodo`) | None |
| [`mona fetch`](#mona-fetch) | Download missing remote files declared in `mona.toml` | Missing remote sources | Stats existing; writes missing remote files |
| [`mona lock`](#mona-lock) | Measure declared files into `mona.lock` or prune undeclared records | Missing remote sources with `--fetch` | Hashes selected files and downloads missing remote files with `--fetch` (none with `--prune`) |
| [`mona restore`](#mona-restore) | Restore and verify files against matching `mona.toml` and `mona.lock` | Missing remote sources | Verifies existing; writes missing remote files |
| [`mona status`](#mona-status) | Compare `mona.toml` with `mona.lock` | No | None |
| [`mona check`](#mona-check) | Verify files recorded in `mona.lock` offline | No | Reads and hashes selected files |

## Global options and project discovery

```text
mona [--project DIR] [-V | --version] [-h | --help] COMMAND ...
```

| Option | Description |
| --- | --- |
| `--project DIR` | Use `DIR` as the project root. Skips parent discovery; `DIR` must exist and be a directory (exits `2` otherwise). All `out` paths and `add local` paths are resolved relative to `DIR`. |
| `-V`, `--version` | Print `mona <version>` to stdout and exit `0`. |
| `-h`, `--help` | Show command or subcommand help and exit `0`. |

### Environment variables

- `NCBI_API_KEY`: Optional API key sent to HTTPS NCBI Datasets and E-utilities endpoints to raise rate limits during `search`, `add`, `fetch`, `lock --fetch`, and `restore`.

### Project root discovery

When `--project` is omitted, `mona` determines the project root by command:

- **`search`**: Runs anywhere without a project.
- **`init`**: Uses the current working directory.
- **`add`, `fetch`, `lock`, `restore`, `status`, `check`**: Walk upward from the current working directory through its parent directories checking for `mona.toml` or `mona.lock`:
  - The first directory containing `mona.toml` becomes the project root.
  - If a directory contains `mona.lock` without `mona.toml`, `add` uses the current working directory (so a new project can start there), whereas `fetch`, `lock`, `restore`, `status`, and `check` select that directory (and commands that require `mona.toml` then exit `2`).
  - If neither file exists in the current working directory or any ancestor, `add` uses the current working directory, while `fetch`, `lock`, `restore`, `status`, and `check` exit `2`.

!!! note "Concurrency and TSV formatting"
    Project commands serialize concurrent writes to the same project directory automatically.

    TSV output always starts with a header row. Null/empty fields render as empty cells, and `\`, `\t`, `\r`, and `\n` inside cells are escaped as `\\`, `\t`, `\r`, and `\n`.

### `OUT` operands

Commands that accept `[OUT ...]` (`fetch`, `lock`, `restore`, `status`, `check`) require exact project-relative destination paths. `mona` deduplicates and sorts operands lexicographically, then validates the entire selection before opening data files, resolving remote locations, transferring bytes, or writing project files.

| Command | Valid `OUT` input set |
| --- | --- |
| `fetch`, selective `lock`, selective `restore` | Paths declared in `mona.toml` |
| `check` | Paths recorded in `mona.lock` |
| `status` | Union of paths in `mona.toml` and `mona.lock` (or `mona.toml` alone if `mona.lock` is absent) |

Passing any `OUT` operand outside the command's input set fails immediately with exit `2`.

---

## `mona init`

Create an empty format-6 manifest (`version = 6`, `input = []`) in the project root.

### Synopsis

```sh
mona init
```

### Behavior

- If `mona.toml` does not exist, writes `version = 6` and `input = []` atomically and prints `mona: created <path>` to stderr.
- If `mona.toml` already exists, leaves it untouched and prints `mona: <path> already exists` to stderr.
- Writes nothing to stdout.

---

## `mona search`

Search reference catalogs, inspect public read distributions, or list files in a Zenodo record without requiring a project.

### `mona search reference`

```sh
mona search reference [QUERY] [OPTIONS]
```

| Argument / Option | Description |
| --- | --- |
| `QUERY` | Optional free-text catalog query matched against species, taxon, assembly, release, annotation, format, and member path. |
| `--provider PROVIDER` | Limit search to one provider: `ncbi_refseq`, `ncbi_genbank`, `ensembl`, or `gencode`. |
| `--assembly TEXT` | Filter by assembly label or accession (for example, `GRCh38` or `GCF_000001405.40`). |
| `--species TEXT` | Filter by species key, scientific name, or common name (for example, `homo_sapiens`). |
| `--taxon N` | Filter by positive integer NCBI taxonomy ID (for example, `9606`). |
| `--release TEXT` | Filter by provider release identifier (for example, `46`, `M36`, `116`, or `2025-07`). |
| `--annotation TEXT` | Filter by annotation label or release. |
| `--format EXT` | Filter by normalized file format (for example, `fasta`, `gtf`, `gff3`). |
| `--file GLOB` | Match distribution-relative member paths (or basenames if `GLOB` has no `/`) using case-sensitive globbing. Repeatable; matches any supplied pattern. |

Queries the selected provider (or all four providers if `--provider` is omitted) and prints matching members. Empty results print the header row and exit `0`.

<div class="mona-tsv" role="region" aria-label="mona search reference TSV output" tabindex="0" markdown="block">

```text
provider	species	taxon	assembly	release	annotation	format	file
ensembl	homo_sapiens	9606	GRCh38	116	116	fasta	fasta/homo_sapiens/dna/Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz
```

</div>

### `mona search reads`

```sh
mona search reads ACCESSION [--distribution {ena_fastq,submitted,sra}]
```

| Argument / Option | Description |
| --- | --- |
| `ACCESSION` | Required accession (`GSE`, `GSM`, `PRJNA`, `PRJEB`, `PRJDB`, `[SED]RP`, `[SED]RX`, `[SED]RS`, `[SED]RR`, `SAMN`, `SAMEA`, or `SAMD` followed by digits). Unrecognized accessions exit `2`. |
| `--distribution VALUE` | Archive distribution to inspect: `ena_fastq` (default), `submitted`, or `sra`. |

Expands study, sample, experiment, run, or GEO accessions to sequencing runs, prints one row per available file (`status = ok`) sorted by `run`, and one row (`status = unavailable`) for any run lacking public files in that distribution. Writes diagnostics to stderr when targets or runs lack public files; exits `2` if no runs exist for the accession.

<div class="mona-tsv" role="region" aria-label="mona search reads TSV output" tabindex="0" markdown="block">

```text
accession	run	experiment	sample	geo_sample	archive	distribution	file	size_bytes	checksum	status
SRR1039508	SRR1039508	SRX384345	SAMN02422669		ena	ena_fastq	SRR1039508_1.fastq.gz	1850861369	md5:1b11d6b66f26149334bc152398e0f105	ok
```

</div>

### `mona search zenodo`

```sh
mona search zenodo TARGET [--file GLOB ...]
```

Accepts a numeric record ID, a Zenodo DOI (optionally prefixed with `doi:`), or a Zenodo record or DOI URL. Resolves a concept DOI to a specific published version and prints `record`, `doi`, `file`, `size_bytes`, `checksum`, and `status` as TSV. The `record` column gives the version-specific ID.

Repeat `--file GLOB` to select files matching any supplied pattern. Globs match full file keys, or also basenames if the pattern has no `/`.

---

## `mona add`

Resolve concrete input sources and write `[[input]]` entries to `mona.toml` without downloading or hashing data files. If `mona.toml` does not exist yet in the target project root, `mona add` creates it (unless `--dry-run` is given).

```sh
mona add [--dry-run] [--replace] reference [FILTERS] [--out PATH | --out-dir DIR]
mona add [--dry-run] [--replace] reads ACCESSION [--distribution VALUE] [--out PATH | --out-dir DIR]
mona add [--dry-run] [--replace] zenodo TARGET [--file GLOB ...] [--out PATH | --out-dir DIR]
mona add [--dry-run] [--replace] url URL [--checksum ALGORITHM:HEX] [--out PATH | --out-dir DIR]
mona add [--dry-run] [--replace] local PATH [PATH ...]
```

Parent options appear before the subcommand (`reference`, `reads`, `zenodo`, `url`, or `local`):

| Option | Description |
| --- | --- |
| `--dry-run` | Resolve metadata, validate paths, and print planned actions (`out`, `action`, `changes`) without creating or modifying `mona.toml` or any data files. |
| `--replace` | Allow replacing the `source` of an existing `out` in `mona.toml` when the normalized source differs. Leaves `mona.lock` and data files untouched. |

### `mona add reference`

Accepts the same filter options as [`mona search reference`](#mona-search-reference) (`--provider`, `--assembly`, `--species`, `--taxon`, `--release`, `--annotation`, `--format`, repeatable `--file GLOB`), plus `--out PATH` or `--out-dir DIR`. Selection must match exactly one distribution (exit `2` if zero or multiple distributions match) and every `--file` glob must match at least one member.

- Default placement: `data/<provider>/<member>` (or `DIR/<member>` with `--out-dir DIR`).

### `mona add reads`

Accepts `ACCESSION`, `--distribution {ena_fastq,submitted,sra}` (default `ena_fastq`), plus `--out PATH` or `--out-dir DIR`. Every resolved run must have public files in the requested distribution (exit `2` if any target or run is unavailable).

- Default placement: `data/<run>/<member>` when `ACCESSION` is a single run; `data/<accession>/<run>/<member>` when expanding a study, sample, or GEO accession (or `DIR/<run>/<member>` with `--out-dir DIR`).

### `mona add zenodo`

Accepts the same `TARGET` and repeatable `--file GLOB` as [`mona search zenodo`](#mona-search-zenodo), plus `--out PATH` or `--out-dir DIR`. Every supplied glob must match at least one file (exit `2` otherwise). The declaration pins the published record version and exact file key.

- Default placement: `data/zenodo/<record>/<member>` (or `DIR/<member>` with `--out-dir DIR`).

To register the version you inspected and lock its TSV files, use the ID from the `record` column in the second command:

```sh
mona search zenodo "$ZENODO_DOI" --file '*.tsv'
mona add zenodo "$ZENODO_RECORD_ID" --file '*.tsv' --out-dir data/tables
mona lock --fetch
```

### `mona add url`

Accepts a shareable `http`, `https`, or `ftp` `URL` (see [URL rules](schemas.md#shareable-url-rules)), optional `--checksum ALGORITHM:HEX` (`md5:<32 hex>` or `sha256:<64 hex>`), plus `--out PATH` or `--out-dir DIR`.

- Default placement: `data/<basename>` (or `DIR/<basename>` with `--out-dir DIR`), falling back to `download` when the URL path has no usable filename.

### `mona add local`

Accepts one or more project-relative `PATH` operands. Does not accept `--out` or `--out-dir`; each supplied `PATH` becomes its own `out`.

### Placement, conflict, and output rules

- `--out PATH` and `--out-dir DIR` are mutually exclusive; `--out` requires a single-file selection, and `--out-dir .` places files relative to the project root.
- Validates all `out` paths, project confinement, destination collisions, and on-disk placement (existing non-regular files or non-directory parents at `out` exit `2`).
- Reuses identical existing declarations without rewriting `mona.toml`; rejects differing sources at an occupied `out` with exit `2` unless `--replace` is given.

=== "Normal output"

    <div class="mona-tsv" role="region" aria-label="mona add TSV output" tabindex="0" markdown="block">

    ```text
    out
    refs/mt.fa.gz
    ```

    </div>

=== "`--dry-run` output"

    `action` is `add`, `reuse`, or `replace`. `changes` lists `key: 'old' -> 'new'` differences (using `(not declared)` for added or removed keys) when `action` is `replace`.

    <div class="mona-tsv" role="region" aria-label="mona add dry-run TSV output" tabindex="0" markdown="block">

    ```text
    out	action	changes
    refs/mt.fa.gz	add	
    ```

    </div>

---

## `mona fetch`

Acquire missing remote files declared in `mona.toml` without reading or writing `mona.lock`.

```sh
mona fetch [--jobs N] [OUT ...]
```

| Argument / Option | Description |
| --- | --- |
| `--jobs N` | Positive integer maximum number of concurrent transfers (default: `4`). |
| `OUT ...` | Optional project-relative paths declared in `mona.toml`. Defaults to all declared inputs. |

- Validates all `OUT` operands against `mona.toml` and checks destination collisions upfront.
- Reports any regular file already at `out` before transfer as `present` without opening or hashing it.
- Fails with exit `1` if a missing `out` has `kind = "local"`.
- Downloads missing remote files into temporary staging files, verifies available upstream sizes and checksums and any declared `url` `checksum` during transfer, and publishes atomically per file. If another process creates the destination during transfer, verifies that its bytes match the downloaded file. On failure, discards incomplete staging files and preserves existing destinations.

<div class="mona-tsv" role="region" aria-label="mona fetch TSV output" tabindex="0" markdown="block">

```text
out	status
fastq/sample_R1.fastq.gz	present
refs/mt.fa.gz	fetched
```

</div>

`status` is `present` or `fetched`, sorted by `out`.

---

## `mona lock`

Record measured byte sizes and SHA-256 digests in `mona.lock`, or prune records for paths removed from `mona.toml`.

```sh
mona lock [--fetch] [--jobs N] [OUT ...]
mona lock --prune
```

| Argument / Option | Description |
| --- | --- |
| `--fetch` | Download any missing remote inputs and compute their digests during the transfer. Requires every selected local input to be present. Cannot be combined with `--prune` (exits `2`). |
| `--jobs N` | Positive integer maximum number of concurrent transfers (default: `4`). Requires `--fetch` (exits `2` otherwise). |
| `--prune` | Drop records from `mona.lock` whose `out` paths are absent from `mona.toml`, without opening any data files. Cannot be combined with `OUT` operands (exits `2`). |
| `OUT ...` | Optional project-relative paths declared in `mona.toml` (only valid without `--prune`). |

`mona lock` operates in three modes:

1. **Full snapshot (`mona lock`)**: Starts from an empty record set without reading the previous lock, measures every declared file in `mona.toml`, and writes a complete `mona.lock` atomically (dropping any previously locked paths no longer in `mona.toml`).
2. **Selective update (`mona lock OUT ...`)**: Starts from the existing `mona.lock` (or an empty record set if absent), measures only the selected `OUT` files, updates their `size_bytes` and `sha256`, and carries all unselected records forward verbatim (even undeclared paths; unselected data files need not exist on disk). Rejects destination collisions between carried records and newly selected declarations.
3. **Prune (`mona lock --prune`)**: Drops records whose `out` is no longer declared in `mona.toml` in one atomic write without opening data files. Preserves every surviving record verbatim. If `mona.lock` does not exist or has nothing to prune, writes nothing.

Full and selective lock run offline by default. Both read existing files once to compute SHA-256 and verify any declared `url` `checksum`. With `--fetch`, they validate all selected destinations and local inputs before downloading, then measure missing remote files during transfer and verify any available upstream size or checksum. A failure preserves the previous `mona.lock` byte-for-byte. Successfully downloaded files may remain on disk.

=== "Full or selective (`mona lock [OUT ...]`)"

    Lists each newly measured record sorted by `out`.

    <div class="mona-tsv" role="region" aria-label="mona lock TSV output" tabindex="0" markdown="block">

    ```text
    out	size_bytes	sha256
    refs/mt.fa.gz	5400	f446a3d571e05d3ded44bf1d6c630fdced5e584c6651cf31f62fd4e13cbd1574
    ```

    </div>

=== "Prune (`mona lock --prune`)"

    Lists each pruned `out` path sorted by `out` (header only if no records were pruned).

    <div class="mona-tsv" role="region" aria-label="mona lock --prune TSV output" tabindex="0" markdown="block">

    ```text
    out
    data/old.tsv
    ```

    </div>

---

## `mona restore`

Restore missing files using the sources in `mona.toml` and verify all selected files using the sizes and SHA-256 digests in `mona.lock`.

```sh
mona restore [--jobs N] [OUT ...]
```

| Argument / Option | Description |
| --- | --- |
| `--jobs N` | Positive integer maximum number of concurrent transfers (default: `4`). |
| `OUT ...` | Optional project-relative paths declared in `mona.toml`. Defaults to the union of `mona.toml` and `mona.lock` paths. |

- Requires both `mona.toml` and `mona.lock` (exits `2` if either is missing).
- Validates the entire requested scope upfront before resolving archive locations, transferring bytes, or creating files:
  - In a full restore (no `OUT` operands), the scope is the union of `mona.toml` and `mona.lock`. Any `removed` or `unlocked` entry aborts with exit `1`.
  - In a selective restore (`OUT ...`), operands are validated against `mona.toml` first (so an undeclared path exits `2`, even if present in `mona.lock`), and any `unlocked` selection aborts with exit `1`.
- For each valid (`locked`) path:
  - If a regular file already exists at `out`, verifies its `size_bytes` and `sha256` against `mona.lock`. Matching files are reported as `present` without network access; differing bytes or non-regular files fail with exit `1` without overwriting the destination.
  - If missing and `kind = "local"`, fails with exit `1` (`Missing local input: supply the file at this path`).
  - If missing and remote, locates the file (`url` literally, or fresh archive lookup for `reads`, `reference`, or `zenodo`), downloads to a staging file, verifies both `size_bytes` and `sha256` against `mona.lock`, and publishes atomically to `out`.

<div class="mona-tsv" role="region" aria-label="mona restore TSV output" tabindex="0" markdown="block">

```text
out	status
fastq/sample_R1.fastq.gz	present
refs/mt.fa.gz	restored
```

</div>

`status` is `present` or `restored`, sorted by `out`.

---

## `mona status`

Compare `out` paths in `mona.toml` and `mona.lock` offline without opening data files.

```sh
mona status [--check] [OUT ...]
```

| Argument / Option | Description |
| --- | --- |
| `--check` | Exit `1` if `mona.lock` is missing or any selected path has a status other than `locked`. |
| `OUT ...` | Optional project-relative paths in the union of `mona.toml` and `mona.lock` (or `mona.toml` alone when `mona.lock` does not exist). |

- Assigns one status per selected `out`:
  - `locked`: Present in both `mona.toml` and `mona.lock`.
  - `unlocked`: Present in `mona.toml`, absent from `mona.lock` (all declarations are `unlocked` when `mona.lock` does not exist).
  - `removed`: Present in `mona.lock`, absent from `mona.toml`.
- Without `--check`, exits `0` after printing all statuses. With `--check`, exits `1` if `mona.lock` is missing or any reported row is not `locked`.

<div class="mona-tsv" role="region" aria-label="mona status TSV output" tabindex="0" markdown="block">

```text
out	status
data/old.tsv	removed
fastq/sample_R1.fastq.gz	unlocked
refs/mt.fa.gz	locked
```

</div>

---

## `mona check`

Verify files recorded in `mona.lock` offline by reading their bytes and comparing size and SHA-256 against the lock. Works without `mona.toml`.

```sh
mona check [OUT ...]
```

| Operand | Description |
| --- | --- |
| `OUT ...` | Optional project-relative paths recorded in `mona.lock`. Defaults to all locked paths. |

- Requires a valid format-6 `mona.lock` (exits `2` if missing or invalid). Does not read `mona.toml`.
- Reads every selected file in place and compares its measured byte size and SHA-256 against `mona.lock`:
  - `ok`: Regular file exists at `out` and matches locked `size_bytes` and `sha256`.
  - `missing`: File or parent directory does not exist.
  - `unreadable`: Path is not a regular file, cannot be read, violates project confinement, or collides with another selected destination.
  - `mismatch`: File is readable, but its byte size or SHA-256 differs from `mona.lock`.
- Exits `0` if and only if every selected path is `ok` (including an empty `mona.lock`), and exits `1` otherwise.

<div class="mona-tsv" role="region" aria-label="mona check TSV output" tabindex="0" markdown="block">

```text
out	status	sha256
refs/mt.fa.gz	ok	f446a3d571e05d3ded44bf1d6c630fdced5e584c6651cf31f62fd4e13cbd1574
```

</div>

`sha256` reports the expected digest from `mona.lock`.

---

## Exit codes

| Code | Meaning |
| --- | --- |
| `0` | Success (including `mona init` when `mona.toml` exists, and `mona status` without `--check` when differences are present). |
| `1` | Data, consistency, verification, or transfer failure: missing local input, HTTP/FTP/OS I/O error, checksum or digest mismatch, `restore` conflict with `mona.lock` (`removed`, `unlocked`), `lock` missing/unreadable file, `status --check` missing lock or non-`locked` entry, `check` any non-`ok` entry, or concurrent project metadata modification. |
| `2` | Usage, configuration, or schema error: invalid CLI arguments (`argparse` errors, `lock --prune` with `OUT`), missing `--project` directory, missing required `mona.toml` or `mona.lock`, invalid or unsupported schema version, invalid/unknown `OUT` operand, unsafe or colliding destination path, or invalid/ambiguous `search`/`add` selection (or empty `add` selection). |
| `130` | Interrupted (`KeyboardInterrupt`). |
