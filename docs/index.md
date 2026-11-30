---
title: Home
---

<span id="mona-documentation"></span><span id="use-the-same-genomic-data-across-your-team"></span>

# Pin genomic datasets to your analysis

mona resolves Ensembl, GENCODE and NCBI references and GEO/SRA read accessions to archive files. Commit `mona.toml` and `mona.lock` to pin file URLs, available checksums and project-relative paths. A locked install retrieves the recorded files and verifies their checksums or sizes.

[GitHub repository](https://github.com/K81ta/mona){ .md-button } <a class="md-button" id="ai-prompt" href="assets/mona-prompt.txt">Open AI prompt</a> <span id="copy-status" role="status"></span>
<script defer src="assets/copy-prompt.js"></script>

<span id="install-mona-with-pixi"></span><span id="install-with-pip-or-uv"></span>

## Install mona

In a new project directory on Linux or macOS, with Python 3.11+, Git and aria2 (`aria2c` 1.35+) installed:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install 'git+https://github.com/K81ta/mona.git@main'
```

[Pixi, uv and aria2 installation instructions](getting-started/install.md)

<span id="quickstart"></span><span id="download-your-first-reference"></span>

## Pin and download an Ensembl FASTA

Run in the same shell to install the human mitochondrial sequence from Ensembl release 116.

```sh
mona init
mona add reference mt --provider ensembl --species homo_sapiens --release 116 \
  --format fasta --file '*.dna.chromosome.MT.fa.gz' --extract
mona install --locked
```

The FASTA is at `data/mt/Homo_sapiens.GRCh38.dna.chromosome.MT.fa`. On another machine, run `mona install --locked` alongside the committed manifest and lockfile to reproduce that path.

=== "mona.toml · selection"

    ```toml
    [reference.mt]
    provider = "ensembl"
    release = "116"
    species = "homo_sapiens"
    format = "fasta"
    file = "*.dna.chromosome.MT.fa.gz"
    extract = true
    ```

=== "mona.lock · file record"

    ```toml
    [[packages.files]]
    path = "mt/Homo_sapiens.GRCh38.dna.chromosome.MT.fa"
    filename = "Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz"
    url = "https://ftp.ensembl.org/pub/release-116/fasta/homo_sapiens/dna/Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz"
    extract = true
    checksum = "bsd:54088:6"
    size_bytes = 5400
    ```

[Full walkthrough](getting-started/first-dataset.md) · [Manifest fields](manifest.md) · [Lockfile fields](reference/lockfile.md)

<span id="start-with-what-you-have"></span><span id="data-sources"></span>

## Download or reproduce a dataset

| Task | Guide |
| --- | --- |
| Download a reference genome by species and release | [Get an Ensembl FASTA](guides/ensembl-fasta.md) |
| Pin an annotation to its release and assembly | [Get a GENCODE GTF](guides/gencode-gtf.md) |
| Download reads for a GEO series, sample or SRA run | [Resolve the accession, select FASTQ or SRA, and lock the run list](guides/sequencing-reads.md) |
| Install the exact inputs from a collaborator's analysis | [Reproduce a shared project](guides/shared-project.md) |

[Supported archives, accession types and formats](reference/supported-data.md)

## Use mona in a pipeline

- **Archive access.** NCBI Datasets retrieves NCBI data packages. Use mona to pin inputs from RefSeq, GenBank, Ensembl, GENCODE and read archives in one project. For reads, mona downloads the format the archive distributes. Use `fasterq-dump` when you need to convert a downloaded SRA archive to FASTQ.
- **Data versioning.** DVC can track files you produce and store them in a remote you manage. A mona lockfile records the upstream files to retrieve for the analysis.
- **Workflow execution.** Run `mona install --locked` when staging inputs, then point Nextflow processes or Snakemake rules at the recorded paths under `data/`. Keep alignment, quantification and other analysis steps in the workflow.
