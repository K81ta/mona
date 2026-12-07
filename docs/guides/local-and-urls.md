# Local files and direct URLs

Declare separately supplied files with `local` and single files at shareable HTTP, HTTPS, or FTP links with `url`.

## Register local files

Place private files at the project-relative paths your analysis opens, then register and lock them:

```sh
mona add local fastq/sample_R1.fastq.gz fastq/sample_R2.fastq.gz
mona lock
```

`local` entries can be mixed freely with public references, reads, or URLs in the same `mona.toml`. In another environment, place byte-identical copies at the declared `out` paths before running `mona restore` or `mona check`.

!!! note "Shared HPC storage"
    Symlinks pointing outside the project directory (`ln -s`) are rejected by project boundary checks; use hard links (`ln`) on the same filesystem to avoid copying large files.

## Register a direct URL

Use `mona add url` for a shareable HTTP, HTTPS, or FTP link that serves the file directly without credentials or pre-signed tokens. For files behind authentication, signed URLs, or controlled-access repositories (such as dbGaP or EGA), download them separately and register them with `mona add local`. For example, register the UCSC hg38 chromosome sizes file using its published MD5 from the [UCSC MD5 inventory](https://hgdownload.soe.ucsc.edu/goldenPath/hg38/bigZips/md5sum.txt):

```sh
mona add url https://hgdownload.soe.ucsc.edu/goldenPath/hg38/bigZips/hg38.chrom.sizes \
  --out refs/hg38.chrom.sizes --checksum md5:c42e9f75fff906c6a7143cb2fac86602
mona fetch refs/hg38.chrom.sizes
mona lock refs/hg38.chrom.sizes
```

`--checksum` is optional and accepts `md5:<hex>` or `sha256:<hex>` for the downloaded bytes. When present, `mona fetch` verifies it during download and `mona lock` verifies it on disk.

To replace a direct URL at an existing `out` path or switch a `local` input to a public URL, see [Updating and publishing](updating-and-publishing.md).
