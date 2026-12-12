# Local and unpublished inputs

Place an unpublished file inside the project and declare its relative path. mona measures the bytes already at that path.

```sh
mona add local:reads/private.fastq.gz --key private_reads
mona sync --request private_reads --offline
mona verify --request private_reads --offline
```

The definition records Content and placement. Share the bytes separately through an approved channel. Review portable definitions and output listings before giving them to others. Portable Snapshots exclude machine-specific paths and credentials. Relative paths, names, sample labels, checksums, and metadata can still reveal details of a study. Local listings and registration output can include absolute paths. Use operating system permissions to keep local state, cache, registration indexes, and approval files private.

For an anonymous direct URL, use the Quickstart pattern with `--sha256` when you have a trusted expected digest. A newly declared mutable URL can serve new bytes over time. The first acquisition measures the current representation. Future restores require the exact pinned Content. Use [publishing](updating-and-publishing.md) to change a Source to an anonymous public location and verify that the deposited bytes match.
