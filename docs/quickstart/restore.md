# Restore an existing project

[Install mona](install.md) if this is your first run. In your analysis checkout, start in the directory containing `mona.toml` and the matching `mona.lock` from the same Git revision. The lock must contain a checksum for each selected file. Place any [separately supplied local inputs](../guides/local-and-urls.md) at their declared paths.

## Restore an existing lock

```sh
mona install
```

mona fetches missing remote inputs, reuses files whose bytes match the lock, and checks local inputs in place. It preserves the lock. If a destination contains different bytes, mona leaves the file in place and reports its path. For a remote input, move the conflicting file aside if you want to restore the locked copy, then rerun the command.

## Try the example

For a small public dataset, clone the repository into a fresh directory and enter the [mitochondrial example](https://github.com/K81ta/mona/tree/main/examples/mt). Git supplies the manifest and lock. The install command supplies the FASTA.

```sh
git clone --depth 1 https://github.com/K81ta/mona.git mona-demo
cd mona-demo/examples/mt
mona install
gzip -dc refs/mt.fa.gz | head -n 1
```

The header starts with `>MT`. The file remains compressed at the path recorded in the lock.

## Verify the installed bytes

```sh
mona install --check
```

Each tab-separated row reports the dataset name, path, status and expected checksum. In the example, look for `mt`, `refs/mt.fa.gz` and `ok`. The check works offline. [Check statuses and exit codes](../reference/commands.md#verify-offline)
