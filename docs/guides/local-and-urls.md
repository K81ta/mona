# Local files and direct URLs { #register-local-files-or-download-from-a-url }

Use `local` for files you will supply separately, such as private reads or a file staged on shared storage. Use `url` for a stable HTTP, HTTPS, or FTP link that the recipient can open without credentials. Both types identify files by the paths your analysis reads. [Local and URL source fields](../reference/manifest.md#local-and-url)

## Register local R1/R2 FASTQs { #local-fastq }

Place the private FASTQs at the paths your analysis uses, then declare both paths and lock the bytes. Run the commands from your project.

```sh
mona add local inputs/sample_R1.fastq.gz inputs/sample_R2.fastq.gz
mona lock
```

Each mate has its own `out` and lock record. Commit the project files with the analysis and keep the FASTQs outside Git. Tell the recipient which private share or transfer to use and which relative path each file belongs at. The recipient copies the exact compressed files into those paths. Renaming during the copy is fine if the resulting paths match `out`. Recompressing the FASTQs can change the locked bytes.

## Restore a public reference alongside private reads { #mixed-inputs }

If your project also needs a public reference, register it alongside the local FASTQs.

```sh
mona add reference --provider ensembl --species homo_sapiens \
  --release 116 --format fasta --file '*.dna.chromosome.MT.fa.gz' \
  --out refs/mt.fa.gz
mona install
mona lock
```

This installation verifies the locked local reads already on disk and fetches the newly declared reference. Share the resulting manifest and lock at the same revision. In a fresh checkout, the recipient supplies both FASTQs first. For example, if the sender's byte-identical files are mounted under `/shared/read-pair`, the recipient runs the following from the checkout.

```sh
mkdir -p inputs
cp /shared/read-pair/sample_R1.fastq.gz /shared/read-pair/sample_R2.fastq.gz inputs/
mona install
mona check
```

Installation restores the missing public reference. The offline check reports a status for the reference and each mate. [Reproduce a checkout](../quickstart/restore.md)

## Download a file from a direct URL { #direct-url }

Use a direct download link when you have one specific file, such as a GEO supplementary table or the UCSC hg38 chromosome sizes. Choose a URL that serves the file itself. For the UCSC example, copy the MD5 for `hg38.chrom.sizes` from the published inventory. [UCSC MD5 inventory](https://hgdownload.soe.ucsc.edu/goldenPath/hg38/bigZips/md5sum.txt)

```sh
mona add url https://hgdownload.soe.ucsc.edu/goldenPath/hg38/bigZips/hg38.chrom.sizes \
  --out refs/hg38.chrom.sizes --checksum md5:c42e9f75fff906c6a7143cb2fac86602
mona install --only refs/hg38.chrom.sizes
mona lock
```

Use `sha256:<hex>` instead if the provider publishes SHA-256, or omit `--checksum` if you have no expected digest. Use the checksum for the downloaded bytes, including the compression wrapper when present. Installation from the recipe verifies a declared checksum. Locking separately measures the size and SHA-256 of every declared file.

### Change a URL or adopt new bytes

Edit the entry's `source` in `mona.toml` and retain its `out`. If the new URL is a mirror of the same bytes, keep the existing file, run `mona lock`, and use `mona install --verify-source --only refs/hg38.chrom.sizes` to test the new source.

If you intend the recipe to supply a replacement, update the URL and checksum as needed and move the existing file aside. Use the manifest recipe for that path, then lock the new contents.

```sh
mv refs/hg38.chrom.sizes ../hg38.chrom.sizes.previous
mona install --from-manifest refs/hg38.chrom.sizes
mona lock
```

`--from-manifest` uses the newly declared recipe without consulting the old lock. If a file is already at `out`, this mode uses it in place and verifies any declared checksum. [Work through the project workflow](update-inputs.md)
