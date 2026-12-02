# Write a manifest

Declare the inputs to an analysis in `mona.toml`. Use UTF-8 TOML and `version = 3` with mona v0.4.0. The name under each table, such as `mt` below, identifies the dataset throughout the CLI and lock.

```toml
version = 3

[reference.mt]
provider = "ensembl"
species = "homo_sapiens"
release = "116"
format = "fasta"
files = ["*.dna.chromosome.MT.fa.gz"]
out = "refs/mt.fa.gz"
```

## Set project defaults

| Field | Type | Meaning |
| --- | --- | --- |
| `version` | Required integer | Set to `3`. |
| `directory` | String, default `"data"` | Base directory for remote datasets, relative to the manifest. |
| `[reference.NAME]` | Table | Select members of one reference distribution. |
| `[reads.NAME]` | Table | Select a sequencing read accession and distribution format. |
| `[url.NAME]` | Table | Declare one directly retrievable file. |
| `[local.NAME]` | Table | Declare one or more local paths. |

Use any combination of these tables. Each name must be unique across all four categories and fit in one path component. Quote names containing a literal dot, for example `[reference."mt.v1"]`. Schema 3 rejects unknown fields.

## Select reference files { #reference-selectors }

Use enough filters to identify one published distribution. Each filter must match. For the MT example, compare the `files` pattern above with the exact `member` in the [pinned file record](lockfile.md#mt-record).

| Field | Type | Meaning |
| --- | --- | --- |
| `provider` | String | `"ncbi_refseq"`, `"ncbi_genbank"`, `"ensembl"`, or `"gencode"` |
| `species`, `taxon` | String, positive integer | A provider-recognized species name or NCBI taxonomy ID |
| `assembly` | String | A versioned assembly accession or a provider-recognized assembly name |
| `release`, `annotation` | Strings | A provider release and annotation identifier. Quote numerical labels such as `"116"`. |
| `format` | String | A member format such as `"fasta"`, `"gtf"`, or `"gff3"` |
| `files` | Nonempty array of strings | Case-sensitive globs for members, including an array for a single pattern |

Patterns match distribution-relative paths. A pattern without `/` can also match the basename. Every supplied pattern must match. Overlapping patterns select each member once. Omitting `files` selects all matching members within the distribution. [Copy an exact file from a search result](../guides/reference-data.md#ensembl-chromosome)

| Source | Release selectors |
| --- | --- |
| RefSeq or GenBank | Use a versioned `GCF_` or `GCA_` accession respectively. `release` selects an assembly release date. For an archived RefSeq annotation, use its official `annotation` identifier, such as `<assembly>-RS_YYYY_MM`. |
| Ensembl | Specify a numbered release or a calendar release in `YYYY-MM` form. Omitting the release selects the current integrated release when applicable. |
| GENCODE | Select human or mouse with `species` or `taxon`. Use a label such as `"46"` or `"M36"`. Omitting the release selects the latest listed release for that species. |

## Select sequencing reads

```toml
[reads.rnaseq]
accession = "SRR1039508"
format = "ena_fastq"
out_dir = "fastq/rnaseq"
```

Supply one `accession` string with an uppercase prefix and digits. The optional `format` string defaults to `"ena_fastq"`. Use `"submitted"` or `"sra"` for a different distribution. mona locks every member of that format for every public run selected by the accession. For a subset, declare individual runs under separate names. [Find supported accessions and formats](supported-data.md#read-formats)

## Declare local files or a URL { #local-and-url }

```toml
[local.sample]
paths = ["inputs/sample_R1.fastq.gz", "inputs/sample_R2.fastq.gz"]

[url.sizes]
url = "https://hgdownload.soe.ucsc.edu/goldenPath/hg38/bigZips/hg38.chrom.sizes"
out = "refs/hg38.chrom.sizes"
checksum = "md5:c42e9f75fff906c6a7143cb2fac86602"
```

| Table | Field | Type and meaning |
| --- | --- | --- |
| `local` | `path` or `paths` | Use one project-relative string or a nonempty array of unique project-relative strings. List the paths explicitly. |
| `url` | `url` | Required string. Use a shareable HTTP, HTTPS, or FTP URL free of credentials and expiring signatures. |
| `url` | `checksum` | Optional string. Supply `md5:<32 hex digits>` or `sha256:<64 hex digits>` for the distributed bytes, including compression. |

Supply local files separately at their declared paths. mona records the size and measured SHA-256 of each. A checksum you provide for a URL becomes the expected digest. A conflicting server digest for the same algorithm causes resolution to fail. [Run the UCSC chromosome sizes recipe](../guides/local-and-urls.md#direct-url)

## Choose project-relative paths { #placement }

| Setting | Result |
| --- | --- |
| Default placement | `<directory>/<name>/`. References retain the member path. Reads retain `<run>/<member>`. Direct URLs use the decoded basename or `download` when the URL lacks a usable basename. |
| `out`, optional string | Set one exact filename. The selection must contain exactly one file. |
| `out_dir`, optional string | Replace the dataset directory and retain the member layout. Use `"."` for the project root. |
| Local `path` or `paths` | Verify the declared paths in place. |

Choose at most one of `out` and `out_dir` for a remote declaration. Local declarations use only their existing paths. Paths start at the directory containing `mona.toml`. Use `/` between components. Parent traversal, paths escaping the project through symlinks, duplicate destinations, file/directory conflicts, and collisions with mona's working files fail validation.

After adding or removing declarations by hand, run `mona lock`. After editing an already locked input, run `mona lock --refresh NAME`. [Update a locked input](../guides/update-inputs.md#refresh-an-input)
