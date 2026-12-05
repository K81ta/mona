# Update a locked input

Prepare a new analysis revision when you change an input source or destination. To run a previously committed revision, [restore its checkout](../quickstart/restore.md).

## Change the path of the mitochondrial FASTA { #refresh-an-input }

Start in the `mt-analysis` project from [Lock inputs for an analysis](../quickstart/new-project.md), with the reference installed and locked. In `mona.toml`, change `out = "refs/mt.fa.gz"` to `out = "refs/human-mt.fa.gz"`. Move the existing data and update the analysis to use the new path.

```sh
mv refs/mt.fa.gz refs/human-mt.fa.gz
mona lock
mona check --only refs/human-mt.fa.gz
git diff -- mona.toml mona.lock
```

The lock contains the same source, size, and SHA-256 under the new path. The old path is gone from the lock. If you do not have the file on disk, run `mona install --from-manifest refs/human-mt.fa.gz` before locking.

## Change the source while keeping the analysis paths

For example, you can switch two separately supplied FASTQs to the corresponding files in a public run. Keep both `out` values and replace each entry's `source` in `mona.toml` with its exact archive, run, format, and member. [See the source fields](../reference/manifest.md#select-sequencing-reads)

If the original bytes are already in place, record the edited recipes with `mona lock`, then verify that the new sources serve exactly those bytes.

```sh
mona lock
mona install --verify-source --only fastq/sample_R1.fastq.gz --only fastq/sample_R2.fastq.gz
```

This downloads both files for verification and discards them. If the archive recompressed one mate, the size or SHA-256 differs and mona reports which path failed. The original files stay in place.

If you intend to replace an existing file with bytes from its edited recipe, move the old file aside first. Run `mona install --from-manifest OUT` for the exact path, then run `mona lock` once all declared files are in place.

## Choose the command for the edit

| Change to the project | Action |
| --- | --- |
| Declare a new input | Run `mona add` or edit `mona.toml`. Run `mona install` if missing remote files need to be fetched, then run `mona lock`. Matching lock records for existing files still apply during installation. |
| Remove a declaration | Delete the entry and run `mona lock`. The old data file stays on disk. |
| Change a source or destination | Edit `mona.toml` and put the intended bytes at the declared path. Use `mona install --from-manifest OUT` if the revised recipe must fetch the file first. Run `mona lock` for the complete revision. |
| Include newly published runs from a study | Run `mona add reads` for the accession again, using the same placement options. Identical entries are reused and newly selected files get their own entries. Install and lock after reviewing the declared paths. |

Run `mona check` before committing the revised manifest and lock. [Read how installation compares the project files](../reference/commands.md#restore-locked-files-and-obtain-new-files)
