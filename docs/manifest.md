---
title: Manifest reference
---

# Manifest reference

Declare datasets in `mona.toml`. This example specifies a RefSeq FASTA and the ENA FASTQ distribution for a GEO series.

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
| `[local.NAME]` | Table | Declare a project-relative file to verify in place. |

Choose a unique name across all four categories. For example, `[reference.sample]` and `[reads.sample]` cannot both exist. Use a single path component such as `mt` or `rnaseq`. Quote names with literal dots, for example `[reference."mt.v1"]`.

## Reference datasets

Choose filters that identify one published distribution. Each supplied selector must match that distribution.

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

mona resolves the accession to its public sequencing runs and records every member of the selected distribution for every run. If a run lacks that format, resolution reports the affected runs and preserves the previous lock.

## Local and URL datasets

```toml
[local.sample]
path = "inputs/sample_R1.fastq.gz"

[url.targets]
url = "https://example.org/releases/v1/targets.bed.gz"
out = "refs/targets.bed.gz"
```

Supply a local input separately at its declared project-relative path. mona records its SHA-256 and size and verifies it in place. For a URL, use a stable, shareable HTTP, HTTPS, or FTP address without credentials. A directly downloaded file defaults to the URL basename, or `download` if the URL has no basename.

## Placement

By default, mona places remote data under `<directory>/<NAME>/`. It preserves distribution-relative member paths for references and `<run>/<member>` paths for reads.

| Field | Meaning |
| --- | --- |
| `out` | Exact project-relative file path. The declaration must select exactly one file. If a refresh selects more, mona reports the count and preserves the previous lock. |
| `out_dir` | Replacement project-relative dataset directory. Retain the relative member layout even for one file. |
| `path` | Project-relative path of a local input, verified in place. |

Remote declarations accept either `out` or `out_dir`. A local declaration accepts neither. Use relative paths with no `..` components. mona rejects paths outside the project, including through symlinks, as well as duplicate destinations, file and directory collisions, and conflicts with `mona.toml`, `mona.lock`, or mona's working paths.

Run `mona lock` after editing the manifest. Review the resulting paths and pin any missing digests before committing the project files. [Manifest edits and refresh](commands.md#resolve-or-refresh-a-lock) · [Restore the exact locked paths](guides/reproduce-a-dataset.md)
