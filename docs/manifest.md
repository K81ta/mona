---
title: Manifest reference
---

# Manifest reference

Declare the data packages for a project in `mona.toml`. This example selects the mitochondrial chromosome from Ensembl release 116 and installs the compressed FASTA at `data/mt/Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz`.

```toml
version = 2

[reference.mt]
provider = "ensembl"
species = "homo_sapiens"
release = "116"
format = "fasta"
file = "*.dna.chromosome.MT.fa.gz"
```

## Project settings

| Field | TOML type | Meaning |
| --- | --- | --- |
| `version` | Integer, required | Set to `2`. |
| `directory` | String, default `"data"` | Installation root. Relative paths start at the project directory. |
| `[reference.<name>]` | Table, optional | Declare one reference package. |
| `[reads.<name>]` | Table, optional | Declare one sequencing reads package. |
| `[local.<name>]` | Table, optional | Verify one project-relative file. |
| `[url.<name>]` | Table, optional | Download one file from its URL. |

Choose a unique name across all four table types. For downloads, mona uses the name as a directory under `directory`. Use a single path component such as `mt` or `reads`. The names `.`, `..`, and `.tmp`, path separators, and drive prefixes are invalid. Quote a name containing a literal dot, for example `[reference."mt.v1"]`.

## Reference packages

Combine the filters below to select files from one published distribution. Every supplied filter must match. All fields are optional, but if you omit both `file` and `files`, the filters must select exactly one file.

| Field | TOML type | Selection |
| --- | --- | --- |
| `provider` | String | One of `"ncbi_refseq"`, `"ncbi_genbank"`, `"ensembl"`, or `"gencode"`. |
| `release` | String | Provider release identifier. Quote numeric releases, for example `"116"`. |
| `taxon` | Positive integer | NCBI taxonomy ID, for example `9606` for humans. |
| `species` | String | Species name recognized by the provider. |
| `assembly` | String | Assembly name or accession recognized by the provider. |
| `annotation` | String | Provider annotation identifier or release label. |
| `format` | String | Published file format, for example `"fasta"`, `"gtf"`, or `"gff3"`. Available formats depend on the distribution. |
| `file` | String | One glob pattern that must match exactly one file. |
| `files` | Nonempty array of strings | Each pattern must match at least one file. mona selects their union and counts overlapping matches once. |

Use either `file` or `files`. Patterns match the full, case-sensitive path relative to the distribution directory. Use `/` between components. The wildcard `*` matches any number of characters, including `/`, and `?` matches one character. For example, `files = ["*.dna.chromosome.*.fa.gz"]` selects matching chromosome FASTAs.

| Provider | Release and assembly filters |
| --- | --- |
| NCBI RefSeq | Use a `GCF_` assembly accession. The `release` field selects the assembly release date. To select an archived annotation, set `annotation` to its release ID, such as `<assembly>-RS_YYYY_MM`. |
| NCBI GenBank | Use a `GCA_` assembly accession. As with RefSeq, `release` selects the assembly release date. |
| Ensembl | Use a numbered release such as `"116"` or a calendar release in `"YYYY-MM"` form. Omitting `release` selects the current integrated release. |
| GENCODE | Select human or mouse using `species` or `taxon`. Human releases use labels such as `"46"` and mouse releases use labels such as `"M36"`. Omitting `release` selects the latest listed release for the species. |

## Sequencing reads packages

| Field | TOML type | Meaning |
| --- | --- | --- |
| `accession` | String, required | An uppercase accession prefix followed by digits. [Supported accession prefixes](commands.md#search-public-data) |
| `format` | String, required | `"ena_fastq"` for archive-distributed FASTQ files, `"submitted"` for original submitted files, or `"sra"` for SRA Normalized files. |

mona resolves the accession to its public sequencing runs and records the files for every run in `mona.lock`. If any run lacks the requested format, resolution stops and reports the affected runs.

## Local and URL packages

```toml
[local.sample]
path = "inputs/sample_R1.fastq.gz"

[url.annotation]
url = "https://example.org/releases/v1/genes.gtf.gz"
filename = "genes.gtf.gz"
```

`local.path` is relative to the project and verified in place. Distribute local files separately. For a URL, use HTTP, HTTPS or FTP and an optional single-component `filename` (default: URL basename). Use a stable address that can be shared without credentials. SSH-transferred files can be declared as local inputs.

## Lock and install paths

Run `mona lock` after editing the manifest. The lock records each declaration with its defaults, the selected files, download URLs, destination paths, and MD5 or SHA-256 hashes and known byte sizes. Unchanged declarations reuse their locked files and run lists. To resolve a package again, run `mona lock --refresh <name>`.

Run `mona install` to place reference files at `<directory>/<name>/<distribution-relative-path>` and reads at `<directory>/<name>/<run>/<filename>`. URL files install under `<directory>/<name>/<filename>`. All archives retain their distribution bytes.

[Lockfile fields and metadata cache](reference/lockfile.md) · [Reproduce a shared project](guides/shared-project.md)
