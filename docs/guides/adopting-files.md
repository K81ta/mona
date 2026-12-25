# Adopt existing research files

Use adoption when the data are already on disk. It measures files in place and evaluates the available evidence about their origin. Run a preview first. A directory scan covers the eligible files below the specified root, so specify a list or table when the directory mixes data with analysis products.

```sh
mona adopt existing-data --format files --details --offline
mona adopt existing-data --format files --offline --apply
```

The standalone form uses the directory you named as the project root. To adopt only a subtree of an existing project, give both the project root and the scan path from your current directory.

```sh
mona --project study adopt study/raw --format files --details --offline
mona --project study adopt study/raw --format files --offline --apply
```

The second form records paths such as `raw/reads.fastq.gz` in the `study` project. The scan path must be inside that project and cannot traverse symlinks. Set `--snapshot existing.mona.json` to save a separate definition during the apply. Keep the original files until the bytes and the new definition are backed up.

## Include provenance and evidence

Use `--metadata FILE` with `--format files` for a newline-separated list, `--format checksums` for checksum output, or `--format csv`/`tsv` for a tabular inventory. In a table, `path` is required and other columns may include `provider`, `accession`, `distribution`, `member`, `url`, `md5`, `sha1`, `sha256`, and `sha512`. Use `--column path=filename`, for example, to map a differently named header. Put adoption metadata within the root you authorized.

```sh
mona adopt existing-data --format tsv --metadata existing-data/acquisition.tsv --details
mona adopt existing-data --format tsv --metadata existing-data/acquisition.tsv --apply
```

Matching current distribution evidence can support a public Source. A historical checksum alone identifies bytes you previously measured and cannot establish that an archive offers them today. Ambiguous, merged, transformed, or unsupported files can be adopted as local Content. `--as-local PATH` explicitly chooses local treatment. `--as-public PATH` requires public evidence. Only use `--allow-url-metadata` after reviewing the URL destinations you supplied.

## Bring in an nf-core/fetchngs output directory

```sh
mona adopt fetchngs-results --format fetchngs --details
mona adopt fetchngs-results --format fetchngs --apply --snapshot fetchngs.mona.json
```

Point to the output tree containing the files and metadata. The adapter recognizes supported nf-core/fetchngs 1.x and 2.0 outputs, including samplesheets and Run metadata when present. Use `--format fetchngs-1` or `--format fetchngs-2` to request a particular adapter. Inspect the disposition and relation in `--details` before applying. Preserve renamed data at their actual paths, and keep concatenated or re-encoded reads local if the archive offers only the original parts. Verify the adopted dataset offline.
