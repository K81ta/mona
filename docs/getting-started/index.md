# Quickstart

Use the compressed UCSC hg38 mitochondrial FASTA to try a complete acquisition and restore. The public file is 5,549 bytes. The steps assume a shell, Python 3.11 or later, and mona 0.8.0.

## Install

For this source tree, run `python -m pip install .` from the checkout in your active Python environment. Once the corresponding distribution is available, use `pip install mona-biodata==0.8.0`, `uv tool install mona-biodata==0.8.0`, or [Pixi](../guides/workflows.md). Run `mona --version` to identify the executable you will use.

## Acquire and pin

Run these commands from a directory where you can create two new folders. The filename and SHA-256 below refer to the **compressed** file. Use the plan to review new download bytes, extra storage, and temporary storage before starting the transfer.

```sh
mona init study
cd study
mona add 'https://hgdownload.soe.ucsc.edu/goldenPath/hg38/chromosomes/chrM.fa.gz' \
  --key mitochondria --output reference/chrM.fa.gz \
  --sha256 4f7735feca8d21054553df68ce6bdca8f188dbcc5f4fba9a5778393be6446581
mona plan --max-download-bytes 6000
mona sync --max-download-bytes 6000
mona list inputs.mona.json --table definition
```

`mona.toml` is your editable declaration. The new `inputs.mona.json` records the Source, placed filename, file size, and SHA-256. Your analysis can open `reference/chrM.fa.gz`. The listing shows the Snapshot ID and Dataset ID.

## Restore in a separate directory and verify

```sh
mkdir ../shared
cp inputs.mona.json ../shared/
cd ../shared
mona restore inputs.mona.json --offline --max-download-bytes 0 --json
mona verify inputs.mona.json --offline
```

The new directory started with only the Snapshot. With the same private cache available, `restore` reports `summary.received_bytes` of `0`. The offline verification reads the restored file and checks its exact bytes. On another machine with an empty cache, omit `--offline` and set `--max-download-bytes 6000` to obtain the same file from the public Source.

A run against UCSC with an empty cache issued one HTTP HEAD for planning and one HTTP HEAD plus one GET for synchronization. The GET delivered 5,549 payload bytes. Listing, cached restoration, and offline verification issued zero HTTP requests. The two placed files matched the declared SHA-256.

See [how mona works](how-mona-works.md) for the state model and [restoring a Snapshot](../guides/restoring-and-verifying.md) for cold or offline restores.
