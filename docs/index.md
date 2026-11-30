---
title: Home
---

<span id="mona-documentation"></span>

# Use the same genomic data across your team

mona is a command-line tool for reference genomes, gene annotations and sequencing reads. Record the files you use in an analysis so a collaborator can fetch the same inputs from public archives.

For example, select the human mitochondrial FASTA from Ensembl release 116. mona records the exact file in `mona.lock`. A colleague who receives your project runs `mona install --locked` to get that FASTA in the same project-relative location.

## Start with what you have

<div class="grid cards" markdown>

-   <span id="quickstart"></span><span id="download-your-first-reference"></span>**Try mona with a small FASTA**

    Follow the mitochondrial example, then check the sequence on disk. [Download your first dataset](getting-started/first-dataset.md)

-   **I know the species and release**

    Choose the reference files your analysis expects. [Get an Ensembl FASTA](guides/ensembl-fasta.md) · [Get a GENCODE annotation](guides/gencode-gtf.md)

-   **I have a GEO or SRA accession**

    See which runs have FASTQ files and how large the download is. [Find reads for an accession](guides/sequencing-reads.md)

-   **I received a mona project**

    Install the files your colleague recorded. [Reproduce a shared project](guides/shared-project.md)

</div>

<span id="install-mona-with-pixi"></span><span id="install-with-pip-or-uv"></span>**Need the CLI?** [Install mona with Pixi, uv or pip](getting-started/install.md).

<span id="data-sources"></span>[Check supported archives and file formats](reference/supported-data.md) · [See how the manifest, lockfile and data directory fit together](getting-started/reproducibility.md)
