# Sequencing reads

Search and register public sequencing runs from ENA, NCBI SRA, and linked GEO records.

## Supported accessions and distributions

`mona search` and `mona add` accept run, experiment, study, sample, BioProject, BioSample, and GEO accessions as `reads:<ACCESSION>`:

| Accession type | Accepted prefixes |
| --- | --- |
| Run | `SRR`, `ERR`, `DRR` |
| Experiment | `SRX`, `ERX`, `DRX` |
| Study | `SRP`, `ERP`, `DRP` |
| Archive sample | `SRS`, `ERS`, `DRS` |
| BioProject | `PRJNA`, `PRJEB`, `PRJDB` |
| BioSample | `SAMN`, `SAMEA`, `SAMD` |
| GEO series or sample | `GSE`, `GSM` |

Select the archive representation with `reads:<ACCESSION>@<DISTRIBUTION>`:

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
mona search reads:SRR1039508@ena_fastq
```

Register both mates under `fastq/rnaseq`:

```sh
mona add reads:SRR1039508@ena_fastq --out-dir fastq/rnaseq
```

`mona add` writes one `[[input]]` entry per file to `mona.toml` and prints the output paths:

```text
out
fastq/rnaseq/SRR1039508/SRR1039508_1.fastq.gz
fastq/rnaseq/SRR1039508/SRR1039508_2.fastq.gz
```

Download the registered files and record their sizes and SHA-256 digests in `mona.lock`:

```sh
mona sync
```

## Find sequencing runs from GEO

Pass a GEO series (`GSE`) or sample (`GSM`) accession with the `reads:` prefix to `mona search` to list its linked runs (for example, [GSE132901](https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc=GSE132901) / `GSM3895924`):

```sh
mona search reads:GSE132901@ena_fastq
```

Inspect `run`, `geo_sample`, `file`, and `source` in the TSV output:

- **Single run**: pass the row's `source` to `mona add`. Use `--file` with the row's `file` to select one file.
- **Whole sample or series**: pass the `GSM` or `GSE` accession with the `reads:` prefix to `mona add`. If stderr reports an `unavailable` run, switch distributions or select available files with `--file` or `--glob`.

!!! note

    `mona add` with a `reads:` source resolves sequencing runs linked from GEO. For GEO supplementary files such as count matrices or peak tables, pass the file's download link to `mona add` as shown in [Local files and direct URLs](local-and-urls.md).

## Keep the paths your analysis already uses

For a single-file selection (such as a single-end run or `.sra` archive), map directly with `--out PATH`. For paired-end reads that must keep custom paths such as `fastq/sample_R1.fastq.gz` and `fastq/sample_R2.fastq.gz`, declare each mate in `mona.toml` using the `archive`, `run`, `distribution`, and `file` (`member`) values reported by `mona search` for the run:

```toml title="mona.toml"
version = 6

[[input]]
out = "fastq/sample_R1.fastq.gz"
source = { kind = "reads", archive = "ena", run = "SRR1039508", distribution = "ena_fastq", member = "SRR1039508_1.fastq.gz" }

[[input]]
out = "fastq/sample_R2.fastq.gz"
source = { kind = "reads", archive = "ena", run = "SRR1039508", distribution = "ena_fastq", member = "SRR1039508_2.fastq.gz" }
```

Then run `mona sync` to place and lock both mates. To switch existing private `local` FASTQs to published archive entries while verifying byte-for-byte identity against your original files, see [Updating and publishing](updating-and-publishing.md#publish-local-files-without-changing-pipeline-paths).
