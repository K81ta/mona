# Update a locked input

Prepare a new revision of your analysis when you change a file selection or destination. To run a previously committed revision, [restore its checkout](../quickstart/restore.md).

## Change the path of the mitochondrial FASTA { #refresh-an-input }

With [mona v0.4.1](../quickstart/install.md), download the tagged manifest and lock into a fresh directory. Commit a baseline so you can inspect exactly what changes.

```sh
mkdir mt-update
cd mt-update
example=https://raw.githubusercontent.com/K81ta/mona/v0.4.0/examples/mt
curl -fsSLO "$example/mona.toml"
curl -fsSLO "$example/mona.lock"
git init
git add mona.toml mona.lock
git commit -m "Record the original MT input"
```

In `mona.toml`, change `out = "refs/mt.fa.gz"` to `out = "refs/human-mt.fa.gz"` under `[reference.mt]`. Refresh that one input and compare both files with the committed revision.

```sh
mona lock --refresh mt
git diff -- mona.toml mona.lock
```

Read the new destination in `spec.out` and `files[0].path`. The Ensembl member still identifies the same compressed FASTA. Locking updates metadata. Installation places the bytes at the revised path.

```sh
mona install --pin --only mt
mona install --check --only mt
mona lock
git add mona.toml mona.lock
git commit -m "Use the human mitochondrial FASTA at its new path"
```

The check reports `ok` for `refs/human-mt.fa.gz`. In a project that already contains the earlier installation, the old file stays at its original path.

## Choose the command for the edit

| Change to the project | Command |
| --- | --- |
| Register a new input through the CLI | `mona add` writes the declaration and lock entry. |
| Add or remove a declaration by editing the manifest | `mona lock` resolves additions and drops removed entries. |
| Edit the selection, placement, expected checksum, or local paths of a locked input | `mona lock --refresh NAME` adopts the edit for that name. |
| Query a study for newly published runs | `mona lock --refresh NAME` retrieves its metadata again. Review the run list before downloading. |

Repeat `--refresh NAME` to refresh several named inputs together. Before sharing a revision, read `unpinned_files` for every dataset in the final `mona lock` summary. Each value should be zero. [Read the lock and refresh rules](../reference/commands.md#resolve-or-refresh-a-lock)
