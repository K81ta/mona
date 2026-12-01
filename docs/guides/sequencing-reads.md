# Get sequencing reads from a GEO or SRA accession

Start with the accession from the paper, including its digits. A GEO series (`GSE`) or sample (`GSM`) can link to sequencing runs. A run accession such as `SRR1039508` selects one run. [All supported accession types](../commands.md#search-public-data)

## Check formats and download size

[Install mona](../getting-started/install.md), then run the search from any directory. Replace the example accession with yours.

```sh
accession=SRR1039508
mona search reads "$accession"
```

For example, the ENA FASTQ row for this run lists two files totaling about 2.47 GB. You can stop after the search to inspect availability without downloading any reads.

Each row describes one run in one available format. Read `files` for its file count and `size_bytes` for the combined download size of those files. For a study, add the sizes across runs **for the format you plan to download**. Comparing the format rows first also shows whether every run offers that format.

Choose `ena_fastq` for archive-distributed FASTQ, `submitted` for the original submitted files, or `sra` for SRA archives. A GEO record needs linked public sequencing runs for this workflow. An archive may offer different formats for different runs.

## Download the selected runs

In your analysis directory, run `mona init` if it is a new project. In the same shell, use the accession you inspected above:

```sh
mona add reads study "$accession" --format ena_fastq
mona lock
mona install --only study
ls data/study/
```

With the default installation directory, each run's files are under `data/study/<run>/`. Check the filenames there for the inputs to your analysis. If mona reports that some runs lack the chosen format, inspect those runs before proceeding. Choose a format available for all intended runs, or add individual run accessions under separate package names. [Read package settings](../manifest.md#sequencing-reads-packages)
