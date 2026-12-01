# Reproduce a dataset

## Restore an existing lock

Start with `mona.toml` and a matching, fully pinned `mona.lock` from the same project revision. [Install mona](../getting-started/install.md) and put any declared local inputs at their project-relative paths. Run the command from the directory containing the manifest or one of its subdirectories.

```sh
mona install
```

Plain install covers every locked input and leaves `mona.lock` unchanged. It restores missing remote files and verifies files already at the locked paths. A missing remote file requires access to its locked bytes. A missing or mismatched local file makes installation fail. A conflicting file stays in place and mona reports its path and the expected and actual digests. For a remote input, move the conflicting file aside if appropriate, then rerun `mona install`.

If separately supplied local files have not arrived, install just the remote inputs you need. For example, in a project with `genome` and `rnaseq` entries:

```sh
mona install --only genome --only rnaseq
```

mona does not check unselected file contents or require those files to be present. This command verifies only the selected inputs.

If the manifest and lock differ, get both from the same revision before retrying. A lock by itself does not define a project. If the lock lists unpinned files, use a fully pinned revision for reproduction. Re-locking and pinning are for deliberately defining or updating a dataset.

After installing, verify all managed files offline with `mona install --check`. Use `mona install --check --only NAME` to verify one dataset. [Install modes and failure codes](../commands.md#install-files)

## Re-lock after changing the inputs

When the analysis needs different inputs, edit `mona.toml`. Use `mona lock` for new or removed declarations. To adopt changes to a previously locked input named `study`, use `mona lock --refresh study`. The same command queries the source again even if its declaration is unchanged. A named refresh preserves every other entry. Review the lock diff for new runs, updated metadata, or changed paths.

If the lock summary reports unpinned files, run `mona install --pin` to acquire and pin their bytes. When every dataset has zero unpinned files, commit both project files to Git. Use plain `mona install` to restore that revision elsewhere or in CI. [Manifest edits and refresh](../commands.md#resolve-or-refresh-a-lock)
