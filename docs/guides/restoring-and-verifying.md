# Restore and verify a Snapshot

A standalone Snapshot carries the paths, digests, sizes, Sources, and relationships. Use an empty destination to avoid conflicts with existing files.

```sh
mona plan paper.mona.json --operation restore --target restored
mona restore paper.mona.json --target restored --max-download-bytes 6000
mona verify paper.mona.json --target restored --offline
```

If the sender provided a Snapshot ID separately, add `--expected-snapshot-id "$paper_id"` to the plan, restore, and verify commands. mona checks the ID before fetching or placing data. Obtain that ID through a channel you trust.

Set the budget for the dataset in your plan. The example uses 6,000 bytes, enough for the [tutorial file](../getting-started/index.md). Without `--target`, a standalone restore uses the current directory. Add `--selection NAME`, `--run ACCESSION`, or `--path RELPATH` to restore just a subset. Check each required relationship and use `materialize --exact` when the analysis expects the declared arrangement.

## Work offline

Before leaving a connected environment, copy the Snapshot and either stage the relevant Content in the private cache, arrange a shared pool on the destination, or bring a separate copy of local-only files. For files already at their declared paths, offline `verify` is sufficient. If they are stored elsewhere, use `mona register --root DIRECTORY --list FILE` to index them for reuse. The list contains relative paths on separate lines.

```sh
mona plan paper.mona.json --operation restore --target restored --offline
mona restore paper.mona.json --target restored --offline
mona verify paper.mona.json --target restored --offline
```

An offline failure identifies bytes mona could not find or verify. When `verify --details` finds a mismatch, its row gives the expected and measured size and SHA-256, plus any separate copies mona verified. A zero payload budget alone does not forbid archive metadata requests. Use `--offline` when no network access is allowed. An independent third party can use the same restore command with network enabled and a suitable cap if the Snapshot contains working public Sources.

## Repair a placed file that has changed

From the project root, first use `verify --details` to identify the changed input and its pin. For the example below, `backup/` must already exist on the same filesystem as `reference/chrM.fa.gz`, and `reference/known-good.fa.gz` is a separately supplied copy that matches the pin.

```sh
mona verify --input mitochondria --details --offline
mona repair --input mitochondria --backup backup/changed.fa.gz \
  --source reference/known-good.fa.gz --offline --dry-run
mona repair --input mitochondria --backup backup/changed.fa.gz \
  --source reference/known-good.fa.gz --offline
mona verify --input mitochondria --offline
```

The first verification reports the expected mismatch. Repair selects one input and requires a measurable changed regular file, an unused backup path, and an independent copy that matches the pin. Omit `--source` to let mona find a usable local copy. The preview shows the proposed backup and additional bytes. Successful repair keeps the modified bytes in the backup and leaves the Snapshot unchanged. If the placed file is missing, use `restore`.
