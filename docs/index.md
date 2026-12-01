---
title: Home
hide:
  - navigation
  - toc
---

# Reproduce the inputs to a bioinformatics analysis

Commit `mona.toml` and `mona.lock` alongside your analysis code. In another checkout, mona restores the selected files at the same paths and verifies their checksums.

[Restore an existing project](quickstart/restore.md){ .md-button .md-button--primary }
[Set up a new project](quickstart/new-project.md){ .md-button }

## Try it with a mitochondrial FASTA

In the [locked example project](quickstart/restore.md#try-the-example), Git supplies `mona.toml` and `mona.lock`. Run the following to restore the human mitochondrial chromosome from Ensembl release 116 and read its first line.

```sh
mona install
gzip -dc refs/mt.fa.gz | head -n 1
```

```text
>MT dna:chromosome chromosome:GRCh38:MT:1:16569:1 REF
```

Use mona for RefSeq, GenBank, Ensembl and GENCODE references, sequencing reads linked to GEO, ENA or SRA accessions, direct URLs, and separately supplied local files. [Supported sources and formats](reference/supported-data.md)
