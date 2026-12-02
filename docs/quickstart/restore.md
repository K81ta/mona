# Restore a checkout

Use [mona v0.4.0](install.md) in the directory containing `mona.toml` and its fully pinned `mona.lock` from the same Git revision. Put any separately supplied local files at their declared paths. If you already have your project files, [install the inputs](#install-the-inputs).

## Get the mitochondrial example { #get-example }

For a small first run, download the two project files from the v0.4.0 tag into a new directory.

```sh
mkdir mt-restore
cd mt-restore
example=https://raw.githubusercontent.com/K81ta/mona/v0.4.0/examples/mt
curl -fsSLO "$example/mona.toml"
curl -fsSLO "$example/mona.lock"
```

The example pins the compressed human mitochondrial FASTA from Ensembl release 116. [Read the tagged project files](https://github.com/K81ta/mona/tree/v0.4.0/examples/mt)

## Install the inputs

```sh
mona install
```

Compare the analysis files in the example before and after installation.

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

Plain installation reads the pinned lock, fetches missing remote members, reuses matching files, and verifies local inputs in place. If a destination contains different bytes, mona reports the conflict and preserves the file. Move the conflicting remote file aside and rerun `mona install` to restore the locked copy.

## Verify the checkout offline { #verify-offline }

```sh
mona install --check
```

<div class="mona-tsv" role="region" aria-label="Offline verification output, tab separated" tabindex="0" markdown="block">

```text
name	path	status	checksum
mt	refs/mt.fa.gz	ok	sha256:f446a3d571e05d3ded44bf1d6c630fdced5e584c6651cf31f62fd4e13cbd1574
```

</div>

Read the first FASTA record with `gzip -dc refs/mt.fa.gz | head -n 1`.

```text
>MT dna:chromosome chromosome:GRCh38:MT:1:16569:1 REF
```

An `ok` row verifies the compressed bytes. The command exits 0 when every selected file matches. [Read the check statuses and exit codes](../reference/commands.md#verify-offline)
