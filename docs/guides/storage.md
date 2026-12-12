# Move data, reclaim workspace space, and use a shared pool

## Rediscover moved files

After manually moving files within a project, use `rediscover` with an explicit directory. It hashes the files it scans and reports matches. The example uses the request key from the Quickstart.

```sh
mona rediscover archive --request mitochondria --offline
mona rediscover archive --request mitochondria --offline --apply --adopt-placement
```

With `--apply --adopt-placement`, a unique verified match per input changes the project-relative paths in the Snapshot. Omit `--adopt-placement` to index the matching bytes for reuse at the original paths. Keep any separate Snapshot that an earlier analysis used. Check `mona status --details` after moving files.

## Release workspace placements

Run this example in a Quickstart project with the original downloaded placement still in use. A manually moved file may have different ownership evidence.

```sh
mona release --input mitochondria --dry-run
mona release --input mitochondria
```

Release checks the placement's origin and whether its bytes can be recovered. An altered file, ambiguous ownership, or lack of a separately verified recovery copy can block release. A concurrent mona release or cache deletion can also prevent recovery evidence from being reserved. A successful release preserves the fixed definition. Routine `sync` skips released placements. To restore after a release, explicitly select the input in a `restore` operation. From the project root, use `mona restore inputs.mona.json --input mitochondria --target . --offline` when the exact bytes remain available locally. Use `mona remove KEY --dry-run` before removing a declaration from Intent.

## Inspect and maintain the private cache

```sh
mona cache usage
mona cache verify
mona cache rebuild
mona cache remove "$sha256:$size" --recovery /path/to/independent/file
```

The last command is a preview. It requires a measurable accessible recovery copy before it can remove anything. Use `--apply` only after reviewing what will be removed. Externally created symlinks to the private content-addressed store are undiscoverable during cache removal. Do not create your own links into that store. mona's supported linked placements use trusted read-only pools. Use `mona inventory DIRECTORY --path RELPATH` to obtain a measured digest and size for a specific external file, or `--recursive` if you intend to scan the directory tree. Registration indexes files where they already reside.

## Reuse byte-identical files on HPC

A pool administrator prepares files and an index in the pool directory:

```sh
mona pool add lab /shared/mona-pool
mona pool update lab /shared/mona-pool/chrM.fa.gz
mona pool update lab /shared/mona-pool/chrM.fa.gz --apply
mona pool verify lab
```

On the HPC side, configure the pool at its mounted location, then copy the Snapshot to the analysis directory.

```sh
mona pool add lab /shared/mona-pool
mona plan paper.mona.json --operation restore --target hpc-data
mona restore paper.mona.json --target hpc-data --offline
mona verify paper.mona.json --target hpc-data --offline
```

Stage any absent files from a network-enabled login node after planning and choosing a cap. Readers need traverse permission on pool directories and read access to the index and file bytes. Only use `pool add --trusted` for a pool whose administrators enforce read-only access and immutable backing entries. If its policy or mount changes, use copy or reflink and remove trust from the local configuration. The `--no-copy` flag is useful for requiring a filesystem optimization, with failure possible on unsupported filesystems. Public registrations or shared pools are accessible according to local permissions. Protect unpublished data and its per-user registration index with file permissions. Complete file and index isolation between studies requires separate accounts or separate readable locations and indexes.

See [configuration and storage](../reference/storage.md) for the index, placement methods, and recovery.
