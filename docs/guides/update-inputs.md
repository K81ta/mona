# Update project inputs

Use these commands when preparing a new revision of an analysis. To run an existing revision, [restore its project files](../quickstart/restore.md).

| Change | Command |
| --- | --- |
| Register a new dataset using the CLI | `mona add …` writes the manifest and lock together. |
| Add or remove a declaration by editing `mona.toml` | `mona lock` resolves additions, drops removed entries and reuses unchanged selections. |
| Edit a previously locked declaration or query its archive again | `mona lock --refresh NAME` re-resolves the named input. Repeat the option for each input you want to refresh. |

For example, to adopt new runs in a study named `rnaseq`, refresh that entry and inspect the added run accessions and paths before downloading.

```sh
mona lock --refresh rnaseq
git diff -- mona.toml mona.lock
```

If the summary reports unpinned files, download and pin them. Check the files and review the final lock before committing.

```sh
mona install --pin --only rnaseq
mona install --check --only rnaseq
mona lock
git diff -- mona.toml mona.lock
```

When all datasets report zero `unpinned_files`, commit the manifest and lock together. Files removed from the selection remain on disk. [Lock updates, default directory changes and named refreshes](../reference/commands.md#resolve-or-refresh-a-lock)
