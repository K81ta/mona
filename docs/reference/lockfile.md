# Read a lockfile

Read `mona.lock` as UTF-8 JSON. In mona v0.4.0 the root field `"lock_version": 3` identifies the file schema. Use `mona add` or `mona lock` to record a selection. Use `mona install --pin` when a remote file still needs a content digest.

## Follow one file from the manifest to the lock { #mt-record }

In the tagged MT example, `datasets.mt.spec.files` retains the requested glob `*.dna.chromosome.MT.fa.gz`. The `resolved` object identifies Ensembl release 116, GRCh38, and human taxon 9606. Read the selected entry in `datasets.mt.files[0]`.

```json
{
  "path": "refs/mt.fa.gz",
  "member": "fasta/homo_sapiens/dna/Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz",
  "url": "https://ftp.ensembl.org/pub/release-116/fasta/homo_sapiens/dna/Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz",
  "size_bytes": 5400,
  "checksum": "sha256:f446a3d571e05d3ded44bf1d6c630fdced5e584c6651cf31f62fd4e13cbd1574",
  "checksum_source": "first-acquisition",
  "bsd_sum": [54088, 6]
}
```

Select the archive file by `member`. Open it in your analysis at `path`. Verify the compressed bytes against `checksum`. [Full example lock](https://github.com/K81ta/mona/blob/v0.4.0/examples/mt/mona.lock) · [Matching declaration](manifest.md#reference-selectors)

## Read the project and dataset fields

| Field | JSON type | Contents |
| --- | --- | --- |
| `lock_version` | Integer | `3` |
| `directory` | String | Effective project-relative default directory |
| `datasets` | Object | Dataset records keyed by name. An empty project can have an empty object. |
| `datasets[NAME].category` | String | `reference`, `reads`, `url`, or `local` |
| `datasets[NAME].spec` | Object | Normalized manifest declaration, including selection and placement. The reads format defaults to `ena_fastq`. Multi-path local inputs and reference patterns are sorted. |
| `datasets[NAME].resolved` | Object for references | Concrete reference identity. `provider` is required. `assembly`, `release`, `annotation`, `species`, `distribution` (strings) and `taxon` (positive integer) identify the distribution where applicable. |
| `datasets[NAME].files` | Nonempty array | One record for each selected file with its exact project-relative path |

Datasets serialize by name and files by path. Installation reads the recorded selection, so a later study expansion enters the lock through a named refresh. [Refresh a selection](commands.md#resolve-or-refresh-a-lock)

## Read a file record { #file-records }

| Field | JSON type | Presence and meaning |
| --- | --- | --- |
| `path` | String | Required. Final project-relative path. |
| `member` | String | Required for references and reads. Distribution-relative archive member. |
| `url` | String | Stable transfer location for a reference or reads member, when available. Direct URLs are in `spec.url`. |
| `size_bytes` | Nonnegative integer | Required for local files. Omitted for a remote file of unknown size. |
| `checksum` | String | Expected `md5:` or `sha256:` digest. An unpinned remote file omits this field. Local inputs require SHA-256. |
| `checksum_source` | String | Origin of the expected digest. An absent value leaves the digest origin unspecified. |
| `bsd_sum` | Array of two integers | Published 16-bit BSD sum and count of 1 KiB blocks. These can check a transfer before pinning. |
| `archive`, `run` | Strings | Required for reads. The actual source (`ena` or `ncbi`) and run accession. |
| `experiment`, `sample`, `geo_sample` | Strings | Experiment, archive sample, and GEO sample accessions when available for reads. |

For a local group, match each `files[].path` to the declared path. For reads, match the accession and format in `spec` to each file's resolved run and member. Archive transfer locations with expiring signatures are retrieved at transfer time. The lock retains the identity of the selected member.

## Interpret the checksum origin

| `checksum_source` | Source of the expected digest |
| --- | --- |
| `provider-published` | Read from archive metadata or a server during resolution. |
| `user-declared` | Supplied in a direct URL declaration and verified on transfer. |
| `first-acquisition` | SHA-256 measured on a complete source transfer after checking available size and BSD sum. |
| `local-measurement` | SHA-256 measured in place for a local input at registration or explicit refresh. |

A pinned file has a content digest. Use `mona lock` to read the `unpinned_files` count for every dataset before sharing a revision. [Read the summary columns](commands.md#lock-summary)

## List the recorded paths

List the files in the `rnaseq` dataset before downloading. This includes single-end files and any extra unpaired FASTQs.

```sh
jq -r '.datasets.rnaseq.files[].path' mona.lock
```

After installation, run `mona install --check --only rnaseq` to verify those paths offline. [Read the check output](commands.md#verify-offline)
