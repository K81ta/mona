# Sequencing reads

Search and register public sequencing runs from ENA, NCBI SRA, and linked GEO records.

## Supported accessions and distributions

`mona search reads` and `mona add reads` accept run, experiment, study, sample, BioProject, BioSample, and GEO accessions:

| Accession type | Accepted prefixes |
| --- | --- |
| Run | `SRR`, `ERR`, `DRR` |
| Experiment | `SRX`, `ERX`, `DRX` |
| Study | `SRP`, `ERP`, `DRP` |
| Archive sample | `SRS`, `ERS`, `DRS` |
| BioProject | `PRJNA`, `PRJEB`, `PRJDB` |
| BioSample | `SAMN`, `SAMEA`, `SAMD` |
| GEO series or sample | `GSE`, `GSM` |

Select the archive representation with `--distribution`:

| Distribution | Source | Choose when you need |
| --- | --- | --- |
| `ena_fastq` | ENA | ENA-distributed FASTQ files, including extra unpaired files when present (default). |
| `submitted` | ENA, then NCBI SRA | Original submitter files (FASTQ, BAM, or other formats) when directly retrievable. |
| `sra` | ENA, then NCBI SRA | Normalized `.sra` archives with full quality scores. Excludes SRA Lite, controlled-access, and requester-paid transfers. |

!!! note

    ENA-distributed FASTQs (`ena_fastq`) and original `submitted` files for the same run can differ in compressed bytes even when they contain the same reads.

## Get FASTQ files from a run

Search the `ena_fastq` distribution for run `SRR1039508` first (`search` works outside a project):

```sh
mona search reads SRR1039508 --distribution ena_fastq
```

Check the `file`, `size_bytes`, and `status` columns to confirm each member is available and estimate disk space. An empty `size_bytes` cell means the archive reported no byte count.

Register both mates under `fastq/rnaseq`:

```sh
mona add reads SRR1039508 --distribution ena_fastq --out-dir fastq/rnaseq
```

`mona add reads` writes one `[[input]]` entry per file to `mona.toml` and prints the output paths:

```text
fastq/rnaseq/SRR1039508/SRR1039508_1.fastq.gz
fastq/rnaseq/SRR1039508/SRR1039508_2.fastq.gz
```

Download the registered files and record their sizes and SHA-256 digests in `mona.lock`:

```sh
mona fetch
mona lock
```

## Find sequencing runs from GEO

Pass a GEO series (`GSE`) or sample (`GSM`) accession to `mona search reads` to list its linked runs. For example, [GSE132901](https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc=GSE132901) includes sample `GSM3895924`:

```sh
mona search reads GSE132901 --distribution ena_fastq > series.tsv
cut -f2,5,8,11 series.tsv
```

The selected columns show `run`, `geo_sample`, `file`, and `status`.

- **Single run**: pass a `run` accession from an `ok` row to `mona add reads`.
- **Whole sample or series**: pass the `GSM` or `GSE` accession directly to `mona add reads`. Every selected run must offer the requested `--distribution`; if any row reports `unavailable`, switch distributions or add the `ok` runs individually.

!!! note

    `mona add reads` resolves sequencing runs linked from GEO. For GEO supplementary files such as count matrices or peak tables, use `mona add url` with the file's download link as shown in [Local files and direct URLs](local-and-urls.md).

## Keep the paths your analysis already uses

If your analysis already reads paired FASTQs at custom paths such as `fastq/sample_R1.fastq.gz` and `fastq/sample_R2.fastq.gz`, keep those `out` paths in `mona.toml` and point each `source` to the matching `SRR1039508` member:

```toml title="mona.toml"
version = 5

[[input]]
out = "fastq/sample_R1.fastq.gz"
source = { kind = "reads", archive = "ena", run = "SRR1039508", distribution = "ena_fastq", member = "SRR1039508_1.fastq.gz" }

[[input]]
out = "fastq/sample_R2.fastq.gz"
source = { kind = "reads", archive = "ena", run = "SRR1039508", distribution = "ena_fastq", member = "SRR1039508_2.fastq.gz" }
```

With the original FASTQs still in place, lock them under the updated sources:

```sh
mona lock fastq/sample_R1.fastq.gz fastq/sample_R2.fastq.gz
```

Then verify in a fresh checkout that `mona restore` downloads matching bytes from ENA before sharing the revision; see [Updating and publishing inputs](updating-and-publishing.md) for the full verification workflow.
