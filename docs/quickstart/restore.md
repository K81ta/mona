# Restore an existing project

[Install mona](install.md) if this is your first run. In your analysis checkout, start in the directory containing `mona.toml` and the matching `mona.lock` from the same Git revision. The lock must contain a checksum for each selected file. Place any [separately supplied local inputs](../guides/local-and-urls.md) at their declared paths.

## Restore an existing lock

```sh
mona install
```

mona fetches missing remote inputs, reuses files whose bytes match the lock, and checks local inputs in place. It preserves the lock. If a destination contains different bytes, mona leaves the file in place and reports its path. For a remote input, move the conflicting file aside if you want to restore the locked copy, then rerun the command.

## Verify the installed bytes

```sh
mona install --check
```

Each tab-separated row reports the dataset name, path, status and expected checksum. A status of `ok` means the file matches its lock entry. The check works offline. [Check statuses and exit codes](../reference/commands.md#verify-offline)
