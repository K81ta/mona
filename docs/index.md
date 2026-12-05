---
title: Home
hide:
  - navigation
  - toc
---

# Restore the exact files your analysis opens

<div class="mona-intro" markdown="block">

Keep large inputs outside Git and commit their recipes alongside your code and environment definition. In a fresh checkout, mona restores the files at the same relative paths and verifies their SHA-256 digests.

```sh
python -m pip install 'mona-biodata==0.5.0'
```

<p class="mona-actions" markdown="span">[Quickstart](quickstart/new-project.md){ .md-button .md-button--primary } [GitHub](https://github.com/K81ta/mona){ .md-button }</p>

</div>

## Lock and restore inputs

From an initialized Git repository, lock the two ENA FASTQs for run `SRR1039508` (about 2.47 GB per checkout) and restore them in a fresh clone.

```sh
mona init
mona add reads SRR1039508 --out-dir fastq
mona install
mona lock
git add mona.toml mona.lock && git commit -m "Lock sequencing reads"

git clone . ../analysis-copy && cd ../analysis-copy
mona install
mona check
```

## Features

<div class="grid cards mona-features" markdown="1">

- **Keep analysis paths fixed**

    Keep the path your script opens when you switch from a local file to the same bytes on ENA, RefSeq, or a direct URL.

- **Two files, no hidden state**

    Share `mona.toml` and `mona.lock` with a checkout. The inputs live at their declared paths, with no hidden project directory or shared cache to copy.

- **Offline byte-level verification**

    Run `mona check` to compare file sizes and SHA-256 digests on disk. For a `.gz` file, it checks the compressed bytes, including the gzip wrapper.

- **Fits Git, Pixi, and Conda**

    Commit your input contract in the same Git revision as your analysis scripts and your Pixi or Conda environment definition.

</div>

## Next steps

- **Quickstart** · [Start a new project](quickstart/new-project.md) or [reproduce a checkout](quickstart/restore.md).
- **Core Concepts** · [How the input contract connects a path to its source and bytes](concepts/input-contract.md).
- **Guides** · [Update a project](guides/update-inputs.md) or register [sequencing reads](guides/sequencing-reads.md), [references](guides/reference-data.md), and [local files or URLs](guides/local-and-urls.md).
- **Reference** · [CLI commands and exit codes](reference/commands.md) · [Project file schemas](reference/manifest.md).
