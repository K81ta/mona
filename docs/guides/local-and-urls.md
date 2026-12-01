# Use direct URLs and local files

## Share a public FASTA with separately supplied reads

Start with the [mitochondrial example](../quickstart/restore.md#try-the-example) in `examples/mt`, or the project you [set up from scratch](../quickstart/new-project.md). Put your two FASTQ files at `inputs/sample_R1.fastq.gz` and `inputs/sample_R2.fastq.gz` relative to the manifest. Register the pair under one name and check all three files.

```sh
mona add local inputs/sample_R1.fastq.gz inputs/sample_R2.fastq.gz --name sample
mona install --check
```

mona records each local path, byte size and SHA-256. Commit `mona.toml` and `mona.lock` with the analysis. Send the two FASTQs through your usual data-sharing channel and tell the recipient both project-relative paths.

In another checkout, place the supplied reads at those paths and run:

```sh
mona install
mona install --check
```

mona downloads the public FASTA and verifies the two supplied files in place. If the reads will arrive later, run `mona install --only mt` to restore just the reference first. Once the reads arrive, check the entire project.

## Download a file from a direct URL

Use a stable file URL for a supplementary table or another input distributed outside the supported archive catalogs. Set `TABLE_URL` to the file URL and `TABLE_SHA256` to the publisher's hexadecimal SHA-256 of the distributed file, then run:

```sh
mona add url "$TABLE_URL" --name table --out inputs/table.tsv.gz \
  --checksum "sha256:$TABLE_SHA256"
mona install --only table
```

If the publisher supplies no digest, omit `--checksum` and use `mona install --pin --only table` to pin the first download. [Local and URL manifest fields](../reference/manifest.md#local-and-url-datasets)
