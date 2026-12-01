---
title: Manifest reference
---

# Manifest reference

Declare datasets in `mona.toml`, a UTF-8 TOML file. This page describes schema version `3`, separate from the mona package version. See the [v1.x compatibility contract](project/product-specification.md#v1x-schema-compatibility) and the [matching lockfile schema](reference/lockfile.md).

This example specifies a RefSeq FASTA and the ENA FASTQ distribution for a GEO series.

```toml
version = 3

[reference.genome]
provider = "ncbi_refseq"
assembly = "GCF_002263795.3"
files = ["GCF_002263795.3_ARS-UCD2.0_genomic.fna.gz"]
out = "refs/genome.fa.gz"

[reads.rnaseq]
accession = "GSE132901"
format = "ena_fastq"
out_dir = "fastq/rnaseq"
```

## Project settings

| Field | TOML type | Meaning |
| --- | --- | --- |
| `version` | Integer, required | Set to `3`. |
| `directory` | String, default `"data"` | Default directory for remote datasets, relative to the manifest. |
| `[reference.NAME]` | Table | Declare files from one reference distribution. |
| `[reads.NAME]` | Table | Declare one distribution format for sequencing runs. |
| `[url.NAME]` | Table | Declare a file from a direct URL. |
| `[local.NAME]` | Table | Declare one or more project-relative files to verify in place. |

The four category tables are optional. Choose a unique name across all four categories. For example, `[reference.sample]` and `[reads.sample]` cannot both exist. Use a single path component such as `mt` or `rnaseq`. Quote names with literal dots, for example `[reference."mt.v1"]`. Undocumented keys are invalid in schema version `3`.

## Reference datasets

Choose filters that identify one published distribution. Each supplied selector must match that distribution. The selectors below are optional individually. See [Placement](#placement) for output fields.

| Field | TOML type | Selection |
| --- | --- | --- |
| `provider` | String | `"ncbi_refseq"`, `"ncbi_genbank"`, `"ensembl"`, or `"gencode"`. |
| `assembly` | String | A versioned NCBI assembly accession or a provider-recognized assembly name. |
| `species` | String | Species name recognized by the provider. |
| `taxon` | Positive integer | NCBI taxonomy ID, for example `9606` for humans. |
| `release` | String | Provider release identifier. Quote numeric releases such as `"116"`. |
| `annotation` | String | Provider annotation identifier or release label. |
| `format` | String | File format, for example `"fasta"`, `"gtf"`, or `"gff3"`. |
| `files` | Nonempty array of strings | Quoted glob patterns for the desired files. Use an array even for one pattern. |

Every pattern must match at least one file. mona combines the matching files, counting overlapping matches once. Omit `files` to select all files in that distribution matching the other filters. Patterns match case-sensitive paths relative to the distribution. A pattern without `/` can also match a member’s basename. Use `/` between path components. For example, `files = ["*.dna.chromosome.*.fa.gz"]` selects chromosome FASTAs. Search and copy the `file` value to select a specific member.

| Provider | Release and assembly filters |
| --- | --- |
| NCBI RefSeq | Use a versioned `GCF_` accession. `release` selects an assembly release date. Use the official annotation release identifier, such as `<assembly>-RS_YYYY_MM`, to select an archived RefSeq annotation. |
| NCBI GenBank | Use a versioned `GCA_` accession. `release` selects an assembly release date. |
| Ensembl | Use a numbered release such as `"116"` or a calendar release in `"YYYY-MM"` form. Omitting `release` selects the current integrated release when applicable. |
| GENCODE | Select human or mouse with `species` or `taxon`. Human releases use labels such as `"46"` and mouse releases use labels such as `"M36"`. Omitting `release` selects the latest listed release for the species. |

## Sequencing reads datasets

| Field | TOML type | Meaning |
| --- | --- | --- |
| `accession` | String, required | An uppercase accession prefix followed by digits. [Supported accession prefixes](commands.md#search-public-data) |
| `format` | String, default `"ena_fastq"` | Archive-distributed FASTQs (`"ena_fastq"`), original submitted files (`"submitted"`), or normalized SRA (`"sra"`). |

mona resolves the single accession to its public sequencing runs and records every member of the selected distribution for every run. To select individual runs, use a separate name for each accession. If a run lacks the chosen format, resolution reports the affected runs and preserves the previous lock. See [Placement](#placement) for output fields.

## Local and URL datasets

```toml
[local.sample]
paths = ["inputs/sample_R1.fastq.gz", "inputs/sample_R2.fastq.gz"]

[url.targets]
url = "https://example.org/releases/v1/targets.bed.gz"
out = "refs/targets.bed.gz"
checksum = "sha256:5891b5b522d5df086d0ff0b110fbd9d21bb4fc7163af34d08286a2e846f6be03"
```

| Table | Field | TOML type | Meaning |
| --- | --- | --- | --- |
| `[local.NAME]` | `path` | String | One project-relative file, verified in place. |
| `[local.NAME]` | `paths` | Nonempty array of unique strings | Explicit project-relative files under one input name, each verified in place. Use either `path` or `paths`. |
| `[url.NAME]` | `url` | String, required | Stable, shareable HTTP, HTTPS, or FTP URL without credentials or signatures. |
| `[url.NAME]` | `checksum` | String, optional | Expected digest of the exact bytes served by `url`. Use `md5:<32 hex digits>` or `sha256:<64 hex digits>`. Hex digits are normalized to lowercase in the lock. |

Supply local files separately at their declared paths. mona records each file's SHA-256 and size and verifies it in place. `paths` lists files explicitly and does not scan directories. URL declarations accept the output fields below. If you omit `out`, mona uses the decoded URL basename as the filename, or `download` when the URL has no usable basename.

If a provider publishes a digest separately from the download URL, copy the algorithm and digest into `checksum`. Use the digest of the distributed file itself, including its compression, rather than the digest of a decompressed copy. Replace the example digest and URL with those for your file. mona records the value as a user-declared expectation and verifies it on the first transfer. If the server advertises a different digest for the same algorithm during resolution, mona reports the conflict and preserves the previous lock. [Checksum provenance](reference/lockfile.md#file-records)

## Placement

All project-relative paths start at the directory containing `mona.toml`. By default, mona places remote data under `<directory>/<NAME>/`. It preserves distribution-relative member paths for references and `<run>/<member>` paths for reads.

| Field | TOML type | Meaning |
| --- | --- | --- |
| `out` | String, optional | Exact project-relative file path. The declaration must select exactly one file. If a refresh selects more, mona reports the count and preserves the previous lock. |
| `out_dir` | String, optional | Replacement project-relative dataset directory. Retain the relative member layout even for one file. Use `"."` to place those members directly under the project root. |

Remote declarations accept either `out` or `out_dir`, or neither. A local declaration accepts neither. Use relative paths with `/` between components and no `..` components. `directory` also accepts `"."`. mona rejects paths outside the project, including through symlinks, as well as duplicate destinations, file and directory collisions, and conflicts with `mona.toml`, `mona.lock`, or mona's working paths.

Use `mona lock` for new or removed declarations and `mona lock --refresh NAME` to adopt edits to an existing locked declaration. Review the resulting paths and pin any missing digests before committing the project files. [Manifest edits and refresh](commands.md#resolve-or-refresh-a-lock) · [Restore the exact locked paths](guides/reproduce-a-dataset.md)
