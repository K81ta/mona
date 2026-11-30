---
layout: default
title: Command reference
---

# Command reference

For the documentation overview, see the [guide index](index.md). Run project commands in the directory containing `mona.toml`. Search works without a project. Use `--help` after any command or subcommand to display its options.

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

Search writes a tab-separated table to standard output. Reference columns are `provider`, `release`, `taxon`, `species`, `assembly`, `annotation`, `format`, `filename`, and `url`. Reads columns are `run`, `archive`, `format`, `files` (file count), and `size_bytes` (total bytes). An empty result prints only the header.

## Add a package

```text
mona add reference NAME [reference filters] [--file GLOB | --files GLOB ...] [--extract]
mona add reads NAME ACCESSION --format FORMAT [--extract]
```

Choose a new package name that is unique across references and reads. `add` resolves the declaration and updates both `mona.toml` and `mona.lock`. Resolution failure leaves both files unchanged. Download the files later with `mona install`.

A reference must select one published distribution. With `--file`, exactly one file must match. With `--files`, each pattern must match at least one file and mona selects the union. Omit both when the other filters identify a single file. For reads, `--format` is required and every selected run must provide that format.

Reference files install under `DIR/NAME/` with their relative paths. Reads install under `DIR/NAME/RUN/`. Use `--extract` to verify and expand gzip files during installation. The installed filename loses its `.gz` or `.bgz` suffix.

## Resolve or refresh a lock

```text
mona lock [--refresh NAME ...] [--offline]
```

After editing the manifest, run `mona lock` to resolve new or changed declarations and remove deleted ones from the lock. Unchanged declarations retain their exact files and run lists. To rediscover files for specific packages, pass their names separated by spaces, for example `mona lock --refresh mt`. Unknown names are errors. The command writes the lock only after resolution succeeds.

## Install files

```text
mona install [--locked | --frozen] [--only NAME,...] [--jobs N]
```

| Mode | Behavior |
| --- | --- |
| `mona install` | Resolve new or changed declarations, write the lock if needed, and install the selected packages. |
| `mona install --locked` | Require the entire manifest to match the lock, including the installation directory. A mismatch or missing lock stops installation with exit code 2. Run `mona lock` explicitly to resolve the manifest, then review the lock before retrying. |
| `mona install --frozen` | Read the lock alone and install into its recorded directory. The manifest may be absent. |

`--only` selects packages for installation by name, separated by commas without spaces. In default mode mona still resolves the full manifest. `--jobs` sets the number of simultaneous transfers and defaults to 4. For example, `mona install --locked --only mt --jobs 2` installs the locked `mt` package.

mona stages downloads, verifies locked sizes and checksums when available, and tracks installed files. An untracked regular file at a destination can be reused if extraction is off and it passes the locked checksum and any recorded size. Otherwise mona reports the blocking path and preserves it. Move the file aside before retrying. For a package being reinstalled, mona cleans up previously managed paths that the lock no longer claims. Removing a whole package from the manifest and lock leaves its installed directory in place.

## Cache and credentials

Search and resolution cache metadata in `~/.cache/mona`. Set `MONA_CACHE_DIR` to choose another location. On search, `--refresh` fetches fresh metadata and `--offline` requires a cache hit. On lock, combining `--refresh NAME` with `--offline` resolves the named package from cached metadata. These options concern metadata. Installing missing files still requires their download sources.

Set `NCBI_API_KEY` to use an API key for HTTPS requests to NCBI Datasets and Entrez E-utilities.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Success, including a search with no matches |
| 1 | Network, I/O, transfer, verification, or upstream data error |
| 2 | Invalid arguments, manifest, lock, package selection, or manifest/lock mismatch |
| 130 | Interrupted by the user |

Errors are written to standard error.
