# Reproduce a dataset

## Restore an existing lock

Start with `mona.toml` and a matching, fully pinned `mona.lock` from the same project revision. [Install mona](../getting-started/install.md) and put any declared local inputs at their project-relative paths. Run the command from the directory containing the manifest or one of its subdirectories.

```sh
mona install
```

Plain install restores the paths and original distribution bytes recorded in the lock. It verifies files already on disk and reuses them if they match. A missing remote file requires access to its locked bytes. A conflicting file stays in place and mona reports its path and the expected and actual digests. If that file can be moved aside, rerun `mona install`.

If the manifest and lock differ, get both from the same revision before retrying. A lock by itself does not define a project. If the lock lists unpinned files, use a fully pinned revision for reproduction. Re-locking and pinning are for deliberately defining or updating a dataset.

After installing, verify all managed files offline with `mona install --check`. Use `mona install --check --only NAME` to verify one dataset. [Install modes and failure codes](../commands.md#install-files)

## Re-lock after changing the inputs

When the analysis needs different inputs, edit `mona.toml` and run `mona lock`. This updates changed declarations and keeps files for unchanged selections. Use `mona lock --refresh study` to query the archive again for an unchanged dataset named `study`. Review the lock diff for new runs, updated metadata, or changed paths.

If the lock summary reports unpinned files, run `mona install --pin` to acquire and pin their bytes. When every dataset has zero unpinned files, commit both project files to Git. Use plain `mona install` to restore that revision elsewhere or in CI. [Manifest edits and refresh](../commands.md#resolve-or-refresh-a-lock)
