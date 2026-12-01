# Reproduce a shared project

If a colleague gave you `mona.toml` and `mona.lock`, you already have a project. [Install mona](../getting-started/install.md), open a terminal in the directory containing both files, and run:

```sh
mona install
```

mona checks that the manifest matches the lock, then installs the recorded files in the directory named by the lock (usually `data/`). For a local input, supply the file separately at its project-relative path. Look up a remote package's `files` entries in `mona.lock` for the exact paths under that directory. If the files disagree, get the matching pair from the same revision of the analysis before retrying.

If you received only a lockfile, ask for the matching `mona.toml` from the same revision. Missing data files require access to their recorded download sources.

## Share or update your own project

Commit `mona.toml` and `mona.lock` together alongside the analysis, or send the pair to your colleague. When an analysis deliberately changes inputs, edit the manifest, run `mona lock`, and review the changes in the lock before sharing both files again.

To rediscover files for one unchanged declaration (for example, new runs in a growing study named `study`), use `mona lock --refresh study`. Review the new run list before installing. [How mona reproduces a dataset](../getting-started/reproducibility.md) · [Installation behavior](../commands.md#install-files)
