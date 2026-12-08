# CLI reference

`mona` declares project input files in `mona.toml` and records their byte sizes and SHA-256 digests in `mona.lock`. Commands write UTF-8 tab-separated values (TSV) to stdout and `mona: `-prefixed diagnostics or errors to stderr.

## Command overview

| Command | Purpose | Network | Data files |
| --- | --- | --- | --- |
| [`mona init`](#mona-init) | Create an empty `mona.toml` | No | None |
| [`mona search`](#mona-search) | Search reference catalogs, read archives, or Zenodo records | Yes | None |
| [`mona add`](#mona-add) | Register new `[[input]]` entries in `mona.toml` | Remote archives | None |
| [`mona replace`](#mona-replace) | Replace the `source` of an existing entry in `mona.toml` | Remote archives or `--verify` | None |
| [`mona sync`](#mona-sync) | Restore missing files and verify or record their digests | Missing remote sources (none with `--from`) | Reads selected files and writes missing files (none with `--prune`) |
| [`mona check`](#mona-check) | Verify locked files or compare manifest and lock paths offline | No | Reads and hashes selected files (none with `--manifest`) |

## Global options and project discovery

```text
mona [--project DIR] [-V | --version] [-h | --help] COMMAND ...
```

| Option | Description |
| --- | --- |
| `--project DIR` | Use `DIR` as the project root. Accepts the option before or after any command. Skips parent discovery; `DIR` must exist and be a directory (exits `2` otherwise). All `out` and local input paths are relative to `DIR`. |
| `-V`, `--version` | Print `mona <version>` to stdout and exit `0`. |
| `-h`, `--help` | Show help and exit `0`. |

### Environment variables

- `NCBI_API_KEY`: Optional API key sent to HTTPS NCBI Datasets and E-utilities endpoints to raise rate limits during `search`, `add`, `replace`, and `sync`.

### Project root discovery

When `--project` is omitted, `mona` determines the project root by command:

- **`search`**: Runs anywhere without a project.
- **`init`**: Uses the current working directory.
- **`add`, `replace`, `sync`, `check`**: Walk upward from the current working directory through its parent directories checking for `mona.toml` or `mona.lock`:
  - The first directory containing `mona.toml` becomes the project root.
  - If a directory contains `mona.lock` without `mona.toml`, `add` uses the current working directory (so a new project can start there), whereas `replace`, `sync`, and `check` select that directory (and commands that require `mona.toml` then exit `2`).
  - If neither file exists in the current working directory or any ancestor, `add` uses the current working directory, while `replace`, `sync`, and `check` exit `2`.

!!! note "Concurrency and TSV formatting"
    Project commands serialize concurrent writes to the same project directory automatically.

    TSV output always starts with a header row. Null/empty fields render as empty cells, and `\`, `\t`, `\r`, and `\n` inside cells are escaped as `\\`, `\t`, `\r`, and `\n`.

### `OUT` operands

`OUT` operands are project-relative destination paths. For `sync` and `check`, a trailing `/` expands to paths with that prefix in the command's input set without scanning the filesystem. `mona` deduplicates and sorts selected paths lexicographically, then validates the entire selection before opening data files, resolving remote locations, transferring bytes, or writing project files.

| Command | Valid `OUT` input set |
| --- | --- |
| `replace`, `sync` | Paths declared in `mona.toml` |
| `check` | Paths recorded in `mona.lock` |
| `check --manifest` | Union of paths in `mona.toml` and `mona.lock` (or `mona.toml` alone if `mona.lock` is absent) |

An unknown path or a prefix with no matches exits `2`.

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

Search reference catalogs, inspect public read distributions, or list files in a Zenodo record without requiring a project. Pass a row's `source` and `file` values to `mona add SOURCE --file PATH` or `mona replace OUT SOURCE --file PATH` to select that file.

### Search reference catalogs

```sh
mona search ARCHIVE [--file PATH ...] [--glob PATTERN ...]
```

| Argument / Option | Description |
| --- | --- |
| `gencode:<REL>` | GENCODE release (for example, `46` or `M36`). |
| `ensembl:<REL>/<SPECIES>[/<ASM>]` | Ensembl numbered release and species (for example, `ensembl:116/homo_sapiens/GRCh38.p14`). |
| `ensembl:<YYYY-MM>/<ACC>[/<PROV>/<BUILD>]` | Ensembl integrated release and assembly (for example, `ensembl:2025-07/GCA_000001405.29/ensembl/2025_07`). |
| `refseq:<GCF>[@<ANNOTATION>]` | RefSeq assembly, with an optional annotation release. |
| `genbank:<GCA>` | GenBank assembly. |
| `--file PATH` | Match the literal `file` path. Repeatable. |
| `--glob PATTERN` | Match the `file` path, or the basename when the pattern has no `/`. Case-sensitive and repeatable. |

The selectors apply to all archives. When both are supplied, each matching file appears once.

<div class="mona-tsv" role="region" aria-label="mona search TSV output for references" tabindex="0" markdown="block">

```text
provider	species	taxon	assembly	release	annotation	format	file	source
ensembl	homo_sapiens	9606	GRCh38.p14	116	116	fasta	fasta/homo_sapiens/dna/Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz	ensembl:116/homo_sapiens/GRCh38.p14
```

</div>

### Search sequencing reads

```sh
mona search 'reads:<ACCESSION>[@<DIST>]' [--file PATH ...] [--glob PATTERN ...]
```

| Argument / Option | Description |
| --- | --- |
| `ACCESSION` | Required accession (`GSE`, `GSM`, `PRJNA`, `PRJEB`, `PRJDB`, `[SED]RP`, `[SED]RX`, `[SED]RS`, `[SED]RR`, `SAMN`, `SAMEA`, or `SAMD` followed by digits). Unrecognized accessions exit `2`. |
| `DIST` | Archive distribution to inspect: `ena_fastq` (default), `submitted`, or `sra`. |

Expands accessions to sequencing runs and prints one row per available file (`status = ok`). For multiple runs, `file` includes the `<run>/` prefix. Reports unavailable runs on stderr.

<div class="mona-tsv" role="region" aria-label="mona search TSV output for reads" tabindex="0" markdown="block">

```text
accession	run	experiment	sample	geo_sample	archive	distribution	file	size_bytes	checksum	status	source
SRR1039508	SRR1039508	SRX384345	SAMN02422669		ena	ena_fastq	SRR1039508_1.fastq.gz	1850861369	md5:1b11d6b66f26149334bc152398e0f105	ok	reads:SRR1039508@ena_fastq
```

</div>

### Search Zenodo records

```sh
mona search 'zenodo:<ID-or-DOI>' [--file PATH ...] [--glob PATTERN ...]
```

Accepts a numeric record ID or a Zenodo DOI. Resolves a concept DOI to a specific published version and prints `record`, `doi`, `file`, `size_bytes`, `checksum`, `status`, and `source` as TSV. The `source` column gives the version-specific `zenodo:<ID>`.

---

## `mona add`

Resolve concrete input sources and write `[[input]]` entries to `mona.toml` without downloading or hashing data files. If `mona.toml` does not exist yet in the target project root, `mona add` creates it (unless `--dry-run` is given).

```sh
mona add SOURCE [SOURCE ...] [--file PATH ...] [--glob PATTERN ...] \
  [--out PATH | --out-dir DIR] [--checksum ALGORITHM:HEX] [--dry-run]
```

| Option | Description |
| --- | --- |
| `--dry-run` | Resolve metadata, validate paths, and print `out`, `action`, `source`, and `changes` without creating or modifying `mona.toml` or any data files. |
| `--file PATH`, `--glob PATTERN` | Select files from a single archive source using the same rules as `search`. Every selector must match at least one file. |

### Add reference files

Accepts the same source forms as [reference searches](#search-reference-catalogs), plus `--out PATH` or `--out-dir DIR`.

- Default placement: `data/<provider>/<member>` (or `DIR/<member>` with `--out-dir DIR`).

### Add sequencing reads

Accepts `reads:<ACCESSION>[@<DIST>]`, plus `--out PATH` or `--out-dir DIR`. With no selectors, every resolved run must have public files in the requested distribution (exit `2` otherwise).

- Default placement: `data/<run>/<member>` when `ACCESSION` is a single run; `data/<accession>/<run>/<member>` when expanding a study, sample, or GEO accession (or `DIR/<run>/<member>` with `--out-dir DIR`).

### Add Zenodo files

Accepts `zenodo:<ID-or-DOI>`, plus `--out PATH` or `--out-dir DIR`. The declaration pins the published record version and exact file key.

- Default placement: `data/zenodo/<record>/<member>` (or `DIR/<member>` with `--out-dir DIR`).

To register the version you inspected and lock its TSV files, use the ID from the `record` column in the second command:

```sh
mona search "zenodo:$ZENODO_DOI" --glob '*.tsv'
mona add "zenodo:$ZENODO_RECORD_ID" --glob '*.tsv' --out-dir data/tables
mona sync
```

### Add direct URLs

Accepts a shareable `http`, `https`, or `ftp` `URL` (see [URL rules](schemas.md#shareable-url-rules)), plus `--out PATH` or `--out-dir DIR`. `--checksum ALGORITHM:HEX` (`md5:<32 hex>` or `sha256:<64 hex>`) requires a single direct URL operand.

- Default placement: `data/<basename>` (or `DIR/<basename>` with `--out-dir DIR`), falling back to `download` when the URL path has no usable filename.

### Add local files

Accepts one or more project-relative `PATH` operands. Does not accept `--out` or `--out-dir`; each supplied `PATH` becomes its own `out`.

### Placement, conflict, and output rules

- `--out PATH` and `--out-dir DIR` are mutually exclusive; `--out` requires a single-file selection, and `--out-dir .` places files relative to the project root.
- Validates all `out` paths, project confinement, destination collisions, and on-disk placement (existing non-regular files or non-directory parents at `out` exit `2`).
- Rejects any `out` already declared in `mona.toml` with exit `2`. Use [`mona replace`](#mona-replace) for existing paths.

=== "Normal output"

    <div class="mona-tsv" role="region" aria-label="mona add TSV output" tabindex="0" markdown="block">

    ```text
    out
    refs/mt.fa.gz
    ```

    </div>

=== "`--dry-run` output"

    `action` is `add`. The `source` cell contains the normalized source as JSON after TSV unescaping.

    <div class="mona-tsv" role="region" aria-label="mona add dry-run TSV output" tabindex="0" markdown="block">

    <code style="white-space: pre">out&#9;action&#9;source&#9;changes&#10;refs/mt.fa.gz&#9;add&#9;{"kind": "local"}&#9;</code>

    </div>

---

## `mona replace`

Replace the `source` of an existing `out` in `mona.toml`. Leaves `mona.lock` and data files untouched.

```sh
mona replace OUT SOURCE [--file PATH] [--glob PATTERN] \
  [--checksum ALGORITHM:HEX] [--verify] [--dry-run]
```

| Argument / Option | Description |
| --- | --- |
| `OUT` | An existing path declared in `mona.toml`. |
| `SOURCE` | A local source, direct URL, or archive source resolving to exactly one file. |
| `--file PATH`, `--glob PATTERN` | Select a file from an archive source. |
| `--checksum ALGORITHM:HEX` | Declare an MD5 or SHA-256 checksum for a direct URL. |
| `--verify` | Verify the remote file against `mona.lock` and any `--checksum` before changing the source. |
| `--dry-run` | Print the proposed change without writing `mona.toml`. |

- Use `local` or the exact `OUT` path to set `kind = "local"`. A different local path exits `2`.
- Only `--verify` reads `mona.lock`. It requires a remote replacement and a valid lock (exit `2` otherwise). A missing record for `OUT` exits `1`. Verification reads the full file even if the source is identical or `--dry-run` is set.

<div class="mona-tsv" role="region" aria-label="mona replace TSV output" tabindex="0" markdown="block">

```text
out
refs/mt.fa.gz
```

</div>

With `--dry-run`, output has the same columns as `mona add --dry-run`. `action` is `replace` and `changes` lists the source fields that differ.

---

## `mona sync`

Restore missing files and verify or record their byte sizes and SHA-256 digests in `mona.lock`.

```sh
mona sync [--locked [--from DIR] | --update | --prune] [--jobs N] [OUT ...]
```

| Argument / Option | Description |
| --- | --- |
| `--locked` | Require and verify existing lock records. See [`mona sync --locked`](#mona-sync-locked). |
| `--update` | Measure selected files and record their digests, replacing existing records if their digests differ. |
| `--jobs N` | Positive integer maximum number of concurrent transfers (default: `4`). |
| `--prune` | Drop records whose `out` paths are absent from `mona.toml` without opening data files. Cannot be combined with `--jobs` or `OUT` operands. |
| `OUT ...` | Optional project-relative paths declared in `mona.toml` (only valid without `--prune`). |

`--locked`, `--update`, and `--prune` are mutually exclusive.

1. **Default** — Verify selected files that have lock records and measure selected files without records. A digest mismatch fails before mismatching bytes can replace the recorded content.
2. **Update** — Measure existing files in place and download missing remote files. `--update` can adopt different bytes downloaded for a missing file, subject to any declared URL checksum.
3. **Prune** — Preserve records for declared paths. If `mona.lock` does not exist or has nothing to prune, write nothing.

Default sync and `--update` drop undeclared records when run without operands and carry unselected records forward when run with `OUT` operands. Both modes read existing files once and measure missing remote files during transfer. For paths being measured, both verify available upstream sizes and checksums and any declared URL checksum. A failure preserves the previous `mona.lock` byte-for-byte. Successfully downloaded files may remain on disk.

=== "Full or selective (`mona sync [OUT ...]`)"

    Lists each selected record sorted by `out` for default sync and `--update`.

    <div class="mona-tsv" role="region" aria-label="mona sync TSV output" tabindex="0" markdown="block">

    ```text
    out	size_bytes	sha256
    refs/mt.fa.gz	5400	f446a3d571e05d3ded44bf1d6c630fdced5e584c6651cf31f62fd4e13cbd1574
    ```

    </div>

=== "Prune (`mona sync --prune`)"

    Lists each pruned `out` path sorted by `out` (header only if no records were pruned).

    <div class="mona-tsv" role="region" aria-label="mona sync --prune TSV output" tabindex="0" markdown="block">

    ```text
    out
    data/old.tsv
    ```

    </div>

---

## `mona sync --locked`

Restore missing files from declared sources or a local directory and verify all selected files against `mona.lock`.

```sh
mona sync --locked [--from DIR] [--jobs N] [OUT ...]
```

| Argument / Option | Description |
| --- | --- |
| `--from DIR` | Restore missing files from `DIR/<out>` without network access. Relative `DIR` paths are resolved from the current working directory. `DIR` needs no project files. |
| `--jobs N` | Positive integer maximum number of concurrent transfers (default: `4`). |
| `OUT ...` | Optional project-relative paths declared in `mona.toml`. Defaults to the union of `mona.toml` and `mona.lock` paths. |

- Requires both `mona.toml` and `mona.lock` (exits `2` if either is missing).
- Validates the entire requested scope upfront before resolving archive locations, transferring bytes, or creating files:
  - Without `OUT` operands, the scope is the union of `mona.toml` and `mona.lock`. Any `removed` or `unlocked` entry aborts with exit `1`.
  - With `OUT` operands, an undeclared path exits `2` even if present in `mona.lock`, and any `unlocked` selection aborts with exit `1`.
- Verifies existing files against `mona.lock`. Matching files are reported as `present` without network access. Differing bytes or non-regular files fail with exit `1` without overwriting the destination.
- With `--from`, requires a regular source file for every missing `out`, including `local` inputs, before copying. Source symlinks must resolve within `DIR`.
- Without `--from`, a missing `local` input exits `1`. Missing remote inputs are downloaded from their URL or resolved archive location.
- Verifies each copy or download against the locked `size_bytes` and `sha256` before publishing it atomically to `out`.

<div class="mona-tsv" role="region" aria-label="mona sync --locked TSV output" tabindex="0" markdown="block">

```text
out	status
fastq/sample_R1.fastq.gz	present
refs/mt.fa.gz	restored
```

</div>

`status` is `present` or `restored`, sorted by `out`.

---

## `mona check --manifest`

Compare `out` paths in `mona.toml` and `mona.lock` offline without opening data files.

```sh
mona check --manifest [OUT ...]
```

| Argument / Option | Description |
| --- | --- |
| `OUT ...` | Optional project-relative paths in the union of `mona.toml` and `mona.lock` (or `mona.toml` alone when `mona.lock` does not exist). |

- Assigns one status per selected `out`:
  - `locked`: Present in both `mona.toml` and `mona.lock`.
  - `unlocked`: Present in `mona.toml`, absent from `mona.lock` (all declarations are `unlocked` when `mona.lock` does not exist).
  - `removed`: Present in `mona.lock`, absent from `mona.toml`.
- Exits `1` if `mona.lock` is missing or any reported row is `unlocked` or `removed`, and `0` otherwise.

<div class="mona-tsv" role="region" aria-label="mona check --manifest TSV output" tabindex="0" markdown="block">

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
| `0` | Success (including `mona init` when `mona.toml` exists and `mona sync --prune` when `mona.lock` is absent). |
| `1` | Data, consistency, verification, or transfer failure: missing local input, unusable `--from` source, HTTP/FTP/OS I/O error, checksum or digest mismatch, missing `replace --verify` lock record, `sync --locked` path mismatch, `check --manifest` missing lock or non-`locked` entry, `check` any non-`ok` entry, or concurrent project metadata modification. |
| `2` | Usage, configuration, or schema error: invalid CLI arguments (such as `sync --from` without `--locked`), missing `--project` directory, missing required `mona.toml` or `mona.lock`, invalid or unsupported schema version, invalid `OUT` operand, unsafe or colliding destination path, or invalid source or file selection. |
| `130` | Interrupted (`KeyboardInterrupt`). |
