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

Use mona for RefSeq, GenBank, Ensembl and GENCODE references, sequencing reads linked to GEO, ENA or SRA accessions, direct URLs, and separately supplied local files. [Supported sources and formats](reference/supported-data.md)
