# Get sequencing reads

Use [mona v0.4.1](../quickstart/install.md) and `jq` to list the paths in a lock. Choose `ena_fastq` for FASTQs distributed by ENA, `submitted` for original submitted files, or `sra` for normalized SRA files. Start each recipe in a fresh directory. [Find supported accessions and formats](../reference/supported-data.md#read-formats)

## Get FASTQ files from a run { #run-fastq }

Search for the files deposited for `SRR1039508`. Search works before you initialize a project.

```sh
mkdir run-fastq
cd run-fastq
mona search reads SRR1039508 --format ena_fastq > run.tsv
cat run.tsv
```

Read `run`, `file`, `size_bytes`, `checksum`, and `status` in each row. Each `ok` row describes one available file. An empty size means the archive supplied no byte count. Sum the known sizes before a large download.

```sh
awk -F '\t' 'NR > 1 && $11 == "ok" {bytes += $9; if ($9 == "") unknown++}
  END {printf "%.0f known bytes, %d files of unknown size\n", bytes, unknown}' run.tsv
mona init
mona add reads SRR1039508 --name rnaseq --format ena_fastq --out-dir fastq/rnaseq
jq -r '.datasets.rnaseq.files[].path' mona.lock
mona install --pin --only rnaseq
mona install --check --only rnaseq
```

Before downloading, `jq` prints each planned destination. After installation, read the two mates at these paths.

```text
fastq/rnaseq/
└── SRR1039508/
    ├── SRR1039508_1.fastq.gz
    └── SRR1039508_2.fastq.gz
```

Compare `spec.accession` with each locked `run`, then verify one `ok` row per file. Registering a run includes every member in the requested format, including any extra unpaired FASTQ.

## Find sequencing runs from GEO { #geo-reads }

Start with a GEO series or sample linked to public sequencing runs. For example, series `GSE132901` links to SRA study `SRP201778` and includes kidney sample `GSM3895924`. Save the search table for the series, then display the run accession, GEO sample, file and availability columns. [GEO series record](https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc=GSE132901)

```sh
mkdir geo-reads
cd geo-reads
mona search reads GSE132901 --format ena_fastq > series.tsv
cut -f2,5,8,11 series.tsv
```

To retrieve one run, use a `run` value from an `ok` row. This example takes the first available run and records every FASTQ for that run. If the table contains only `unavailable` rows, search another distribution listed above.

```sh
run=$(awk -F '\t' '$11 == "ok" {print $2; exit}' series.tsv)
mona init
mona add reads "$run" --name sample --format ena_fastq --out-dir fastq/sample
jq -r '.datasets.sample.files[].path' mona.lock
mona install --pin --only sample
mona install --check --only sample
find fastq/sample -type f | sort
```

Read the verified files under `fastq/sample/<run>/`. To record the whole series, register `GSE132901` as the accession in a new dataset. For one GEO sample, pass its `GSM` accession instead. Every run selected by that accession must offer the requested format. A GEO supplementary table with a download link can be [registered by URL](local-and-urls.md#direct-url).
