# Get sequencing reads from a GEO or SRA accession

Start with a full accession from the analysis or publication. A GEO series (`GSE`) or sample (`GSM`) can link to public sequencing runs. A run accession such as `SRR1039508` selects one run. [Supported accession types](../commands.md#search-public-data)

## Find files and estimate download size

[Install mona](../getting-started/install.md), then use the search from any directory. Replace the example accession with yours.

```sh
accession=SRR1039508
mona search reads "$accession" --format ena_fastq
```

Each available row describes one file. To estimate total download size, sum the `size_bytes` column for the selected format. An empty size means the archive did not report one. A row with status `unavailable` identifies a run missing that format.

Use `ena_fastq` (the default) for archive-distributed FASTQs, `submitted` for the original submitted files, or `sra` for normalized SRA files. Search separately for each format you want to compare. For GEO, mona follows links from the requested series or sample to the sequencing runs.

## Register and install the selected format

Run `mona init` in your analysis directory if it is a new project. Use the accession inspected above in the same shell.

```sh
mona add reads "$accession" --format ena_fastq --name rnaseq --out-dir fastq/rnaseq
jq -r '.datasets["rnaseq"].files[].path' mona.lock
mona install --pin --only rnaseq
mona install --check --only rnaseq
```

The `jq` command prints all planned paths before installation, including single-end files and extra unpaired FASTQs. Each run's files install under `fastq/rnaseq/<run>/`. `--pin` acquires digests only for files that still lack one and verifies the existing digests for the others.

Registration requires the selected format for every run in the accession. If an archive lacks that format for some runs, choose a format all intended runs offer, or register specific run accessions under different dataset names. [Read dataset fields](../manifest.md#sequencing-reads-datasets)
