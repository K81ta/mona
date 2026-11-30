# Reproduce a shared project

If a colleague gave you `mona.toml` and `mona.lock`, you already have a project. [Install mona](../getting-started/install.md), open a terminal in the directory containing both files, and run:

```sh
mona install --locked
```

mona checks that the manifest matches the lock, then installs the recorded files in the directory named by the lock (usually `data/`). Look up a package's `files` entries in `mona.lock` for the exact paths under that directory. If the files disagree, get the matching pair from the same revision of the analysis before retrying.

If you received **only** a lockfile, run `mona install --frozen` from its directory to use that snapshot. Both modes need access to the recorded download sources for missing data.

## Share or update your own project

Commit `mona.toml` and `mona.lock` together alongside the analysis, or send the pair to your colleague. When an analysis deliberately changes inputs, edit the manifest, run `mona lock`, and review the changes in the lock before sharing both files again.

To rediscover files for one unchanged declaration (for example, new runs in a growing study named `study`), use `mona lock --refresh study`. Review the new run list before installing. [How mona reproduces a dataset](../getting-started/reproducibility.md) · [Install modes](../commands.md#install-files)
