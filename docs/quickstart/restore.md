# Restore a checkout

Use [mona](install.md) in a checkout containing `mona.toml` and `mona.lock` from the same Git revision. Put any separately supplied local files at their declared paths before installing.

## Get the mitochondrial example { #get-example }

Follow [Lock inputs for an analysis](new-project.md) through the commit step. From inside `mt-analysis`, clone that revision into a new directory with no data files.

```sh
git clone . ../mt-restore
cd ../mt-restore
```

## Install the inputs

```sh
mona install
```

Here is the mitochondrial example before and after installation.

<div class="mona-pair" markdown="block">
<div class="mona-panel" markdown="block">

Before installation

```text
mt-restore/
├── mona.toml
└── mona.lock
```

</div>
<div class="mona-panel" markdown="block">

After installation

```text
mt-restore/
├── mona.toml
├── mona.lock
└── refs/
    └── mt.fa.gz
```

</div>
</div>

Installation verifies files already at their declared paths and fetches missing remote files. If a destination contains different bytes, mona reports the conflict and leaves the file in place. Move the conflicting remote file aside and rerun `mona install` to restore the locked copy. For a local file, supply a copy that matches the lock.

## Verify the checkout offline { #verify-offline }

```sh
mona check
```

An `ok` row for `refs/mt.fa.gz` verifies the compressed bytes. For a larger project, repeat `--only OUT` to check selected paths.

```sh
mona check --only refs/mt.fa.gz
```

Read the first FASTA record with `gzip -dc refs/mt.fa.gz | head -n 1`. Its header begins with `>MT`. [Read the check statuses and exit codes](../reference/commands.md#verify-offline)
