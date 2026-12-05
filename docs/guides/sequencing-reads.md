# Sequencing reads { #get-sequencing-reads }

Choose the distribution your analysis reads. The same run can have several distributions, with different filenames and bytes.

| Format | Choose it when you need |
| --- | --- |
| `ena_fastq` | The FASTQ files ENA distributes for the run. This is the default and fits analyses that read FASTQ directly. |
| `submitted` | The original files supplied by the submitter, which can include FASTQ, BAM, or other formats. Use the reported filenames. |
| `sra` | The normalized SRA file with full quality values, for tools that consume SRA data. mona excludes SRA Lite and does not convert SRA files into FASTQ. |

If an analysis already expects particular compressed files, choose the distribution that supplies those bytes. Files from the same run can differ even when they contain the same reads. [Supported accessions and formats](../reference/supported-data.md#read-formats)

## Get FASTQ files from a run { #run-fastq }

Search for the ENA FASTQ distribution of `SRR1039508`. Search works outside a project.

```sh
mona search reads SRR1039508 --format ena_fastq
```

Read `file` and `status` to identify each available member. For a large download, use the reported `size_bytes` to estimate storage. An empty size indicates that the archive supplied no byte count.

In your project, register the available files under `fastq/rnaseq`.

```sh
mona add reads SRR1039508 --format ena_fastq --out-dir fastq/rnaseq
```

The command prints the full paths and writes them to `mona.toml`. Each mate has its own entry. The analysis can use these paths after installation.

```text
fastq/rnaseq/SRR1039508/SRR1039508_1.fastq.gz
fastq/rnaseq/SRR1039508/SRR1039508_2.fastq.gz
```

If a distribution includes an extra unpaired file, registration gives it a separate entry as well. [Install and lock the registered files](update-inputs.md)

### Keep the paths your analysis already uses

Suppose the analysis already reads two separately supplied FASTQs, and you want to share the same bytes through a public archive. Keep both `out` values in `mona.toml` and replace each `source` with the matching mate. Match the files by the archive member names.

```toml
[[input]]
out = "fastq/sample_R1.fastq.gz"
source = { kind = "reads", archive = "ena", run = "SRR1039508", format = "ena_fastq", member = "SRR1039508_1.fastq.gz" }

[[input]]
out = "fastq/sample_R2.fastq.gz"
source = { kind = "reads", archive = "ena", run = "SRR1039508", format = "ena_fastq", member = "SRR1039508_2.fastq.gz" }
```

With the original files still in place, lock their bytes under the edited sources. Test both archive members before sharing.

```sh
mona lock
mona install --verify-source \
  --only fastq/sample_R1.fastq.gz \
  --only fastq/sample_R2.fastq.gz
```

Verification leaves both mates in place. A different gzip representation fails the size or SHA-256 comparison. Keep a source of the original bytes if you need to reproduce that analysis, or adopt the replacement bytes in a new revision. [Update a source](update-inputs.md) · [Reads source fields](../reference/manifest.md#select-sequencing-reads)

## Find sequencing runs from GEO { #geo-reads }

Use `mona search reads` on a GEO series (`GSE`) or sample (`GSM`) that links to public sequencing runs. For example, series `GSE132901` includes sample `GSM3895924`. [GEO series record](https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc=GSE132901)

```sh
mona search reads GSE132901 --format ena_fastq > series.tsv
cut -f2,5,8,11 series.tsv
```

The columns show the run, GEO sample, filename, and availability. For one run, pass a `run` value from an `ok` row to `mona add reads`. For a whole sample or series, pass its GEO accession directly. Registration requires every selected run to offer the requested format. If a run has an `unavailable` row, search a different distribution or select the available runs individually.

GEO can also list supplementary files such as a count table. To register a supplementary file, use its shareable download link with `mona add url`. The GEO read search lists linked sequencing runs. [Register a direct URL](local-and-urls.md#direct-url)
