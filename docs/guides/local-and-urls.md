# Local files and direct URLs

Declare separately supplied files with `local` and single files at shareable HTTP, HTTPS, or FTP links with `url`.

## Register local files

Place private files at the project-relative paths your analysis opens, then register and lock them:

```sh
mona add fastq/sample_R1.fastq.gz fastq/sample_R2.fastq.gz
mona sync
```

`local` entries can be mixed freely with public references, reads, or URLs in the same `mona.toml`. In another environment, place byte-identical copies at the declared `out` paths before running `mona sync --locked` or `mona check`.

!!! note "Shared HPC storage"
    Keep shared copies at their project-relative paths under `DIR` and run `mona sync --locked --from DIR`. New files use the destination directory's default POSIX ACL or the process `umask`, as for a regular file created there with mode `0666`. Project symlinks must resolve within the project. Use hard links (`ln`) on the same filesystem to avoid copying large files.

## Register a direct URL

Use `mona add URL` for a shareable HTTP, HTTPS, or FTP link that serves the file directly without credentials or pre-signed tokens. For files behind authentication, signed URLs, or controlled-access repositories (such as dbGaP or EGA), download them separately and register them with `mona add PATH`. For example, register the UCSC hg38 chromosome sizes file using its published MD5 from the [UCSC MD5 inventory](https://hgdownload.soe.ucsc.edu/goldenPath/hg38/bigZips/md5sum.txt):

```sh
mona add https://hgdownload.soe.ucsc.edu/goldenPath/hg38/bigZips/hg38.chrom.sizes \
  --out refs/hg38.chrom.sizes --checksum md5:c42e9f75fff906c6a7143cb2fac86602
mona sync refs/hg38.chrom.sizes
```

`--checksum` is optional and accepts `md5:<hex>` or `sha256:<hex>` for the downloaded bytes. `mona sync` verifies it when recording a digest from a download or a file already on disk.

To replace a direct URL at an existing `out` path or switch a `local` input to a public URL, see [Updating and publishing](updating-and-publishing.md).
