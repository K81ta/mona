---
title: Command reference
---

# Command reference

Run project commands in the directory containing `mona.toml`. Search works without a project. Use `--help` after any command or subcommand to display its options.

## Initialize a project

```text
mona init [--directory DIR]
```

Create `mona.toml` in the current directory. `DIR` sets the installation root and defaults to `data`. If a manifest already exists, the command stops and preserves it.

## Search public data

```text
mona search reference [QUERY] [reference filters] [--file GLOB] [--refresh | --offline]
mona search reads ACCESSION [--format FORMAT] [--refresh | --offline]
```

**References.** Supply a free-text query, filters, or both. The following filters also apply to `add reference`. For their TOML equivalents and file-selection rules, see the [manifest reference](manifest.md).

| Option | Value |
| --- | --- |
| `--provider` | `ncbi_refseq`, `ncbi_genbank`, `ensembl`, or `gencode` |
| `--release`, `--annotation` | Provider release or annotation identifier |
| `--taxon`, `--species` | Positive integer taxonomy ID or species name |
| `--assembly` | Assembly accession or provider-supported assembly name |
| `--format` | Reference file format, such as `fasta` or `gtf` |
| `--file` | Case-sensitive glob against the provider's distribution-relative path. Quote the pattern in the shell. |

For example, this search lists the basic GTF annotation for GENCODE release 46.

```sh
mona search reference --provider gencode --species human --release 46 --file 'gencode.v46.basic.annotation.gtf.gz'
```

**Reads.** Supply a full accession, including its numeric part. Search lists the available formats for each run by default. Set `--format` to choose `ena_fastq` (ENA FASTQ), `submitted` (original submitted files), or `sra` (SRA archive).

| Accession type | Accepted prefixes |
| --- | --- |
| Run | `SRR`, `ERR`, `DRR` |
| Experiment | `SRX`, `ERX`, `DRX` |
| Study | `SRP`, `ERP`, `DRP` |
| BioProject | `PRJNA`, `PRJEB`, `PRJDB` |
| BioSample | `SAMN`, `SAMEA`, `SAMD` |
| GEO series or sample | `GSE`, `GSM`. mona follows links to associated sequencing runs. |

Search writes a tab-separated table to standard output. Reference columns are `provider`, `release`, `taxon`, `species`, `assembly`, `annotation`, `format`, `filename`, `relative_path` (copy this value to `add reference --file`), and `url`. Reads columns are `run`, `archive`, `format`, `files` (file count), and `size_bytes` (total bytes). An empty result prints only the header. Reads search writes per-format counts of known, available and missing runs to stderr, with the missing run IDs. Accessions for which no runs could be identified are listed separately. With a requested format, any missing run produces exit code 2 and the available rows are still printed. Without a format, gaps in individual formats are informational. Unresolved accessions produce exit code 2 in either case.

## Add a package

```text
mona add reference NAME [reference filters] [--file GLOB | --files GLOB ...] [--extract]
mona add reads NAME ACCESSION --format FORMAT [--extract]
```

Choose a new package name that is unique across references and reads. `add` resolves the declaration and updates both `mona.toml` and `mona.lock`. Resolution failure leaves both files unchanged. The summary reports runs for reads packages, file count, known transfer bytes and the count of files with unknown sizes. Download the files later with `mona install`. If interrupted after saving the manifest, run `mona lock` to finish resolving it.

A reference must select one published distribution. With `--file`, exactly one file must match. With `--files`, each pattern must match at least one file and mona selects the union. Omit both when the other filters identify a single file. For reads, `--format` is required and every selected run must provide that format.

Reference files install under `DIR/NAME/` with their relative paths. Reads install under `DIR/NAME/RUN/`. Use `--extract` to verify and expand gzip files during installation. The installed filename loses its `.gz` or `.bgz` suffix.

## Resolve or refresh a lock

```text
mona lock [--refresh NAME ...] [--offline]
```

After editing the manifest, run `mona lock` to resolve new or changed declarations and remove deleted ones from the lock. Unchanged declarations retain their exact files and run lists. To rediscover files for specific packages, pass their names separated by spaces, for example `mona lock --refresh mt`. Unknown names are errors. The command writes the lock only after resolution succeeds. Both `lock` and `add` report files whose only published verification is their size. Their byte contents can differ between first downloads of the same lock.

## Install files

```text
mona install [--only NAME,...] [--jobs N]
```

Both project files are required. mona checks the entire manifest against the lock, including the installation directory. A mismatch or missing lock stops installation with exit code 2, before any transfer. After editing the manifest, run `mona lock` and review the result.

`--only` selects locked packages by name, separated by commas without spaces. `--jobs` sets the maximum number of simultaneous transfers and defaults to 4. For example, `mona install --only mt --jobs 2` installs the locked `mt` package.

mona stages downloads and verifies the archive against its locked size and checksum when available. A local SHA-256 identifies the verified output, including extracted files, so the same command can resume after interruption. An existing untracked regular file can also be reused when extraction is off and it passes the locked checksum and any recorded size. A conflict stops installation and names the blocking path. Inspect or move that path before retrying. Files and packages dropped from the lock stay on disk. mona reports retained paths it recognizes from previous installations.

## Cache and credentials

Search and resolution cache metadata in `~/.cache/mona`. Set `MONA_CACHE_DIR` to choose another location. Online lookups reuse successful responses for 24 hours and 404/410 responses for five minutes. A 403 is not cached. Offline lookups can use expired responses. On search, `--refresh` fetches fresh metadata and `--offline` requires a cache hit. On lock, combining `--refresh NAME` with `--offline` resolves the named package from cached metadata. These options concern metadata. Installing missing files still requires their download sources.

Set `NCBI_API_KEY` to use an API key for HTTPS requests to NCBI Datasets and Entrez E-utilities.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Success, including a reference search with no matches |
| 1 | Network, I/O, transfer, verification, or upstream data error |
| 2 | Invalid arguments, manifest, lock, package selection, manifest/lock mismatch, or incomplete requested reads selection |
| 130 | Interrupted by the user |

Errors are written to standard error.

For worked examples, see the [task guides](guides/index.md).
