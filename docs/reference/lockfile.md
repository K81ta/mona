# Read a lockfile

`mona.lock` is a UTF-8 JSON snapshot of the files at the paths in `mona.toml`. mona v0.5.0 requires the top-level integer `"lock_version": 4` when it reads a lock. Run `mona lock` to create or replace the file. Locking reads local files and makes no source requests.

## Follow one file from the manifest to the lock { #mt-record }

Every key in `files` equals the corresponding manifest `out`. Here is the record for the mitochondrial FASTA using the [matching declaration](manifest.md#reference-selectors).

```json
{
  "lock_version": 4,
  "files": {
    "refs/mt.fa.gz": {
      "source": {
        "kind": "reference",
        "provider": "ensembl",
        "distribution": "numbered:116:homo_sapiens:GRCh38",
        "assembly": "GRCh38",
        "release": "116",
        "annotation": "116",
        "species": "homo_sapiens",
        "taxon": 9606,
        "member": "fasta/homo_sapiens/dna/Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz",
        "url": "https://ftp.ensembl.org/pub/release-116/fasta/homo_sapiens/dna/Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz"
      },
      "size_bytes": 5400,
      "sha256": "f446a3d571e05d3ded44bf1d6c630fdced5e584c6651cf31f62fd4e13cbd1574"
    }
  }
}
```

## Read a file record { #file-records }

| Field | JSON type | Meaning |
| --- | --- | --- |
| `lock_version` | Integer | Required at the top level. The value must be `4`. |
| `files` | Object | Required. Records keyed by project-relative output path. An empty project has an empty object. |
| `source` | Object | Required in each record. The concrete source from the corresponding manifest entry. |
| `size_bytes` | Nonnegative integer | Required in each record. Measured size in bytes. |
| `sha256` | String | Required in each record. Measured SHA-256 as 64 lowercase hexadecimal digits without a prefix. |

For a compressed file, mona measures the bytes including the compression wrapper. The same rule applies to all source kinds. A URL's optional `source.checksum` is the expected digest for recipe installation. A locked restore or source verification uses the measured `size_bytes` and `sha256` instead.

mona sorts records by path, so reordering identical manifest entries leaves the lock unchanged. If any file is missing or unreadable, `mona lock` preserves the previous lock. To remove a lock record, remove its manifest entry and run `mona lock` again. The data file stays on disk.

## List or check the recorded paths

Use `jq` to list the output paths in a lock.

```sh
jq -r '.files | keys[]' mona.lock
```

Run `mona check` to verify the lock's files offline. It uses only the lock and the files at the selected paths. [Read the check output](commands.md#verify-offline)
