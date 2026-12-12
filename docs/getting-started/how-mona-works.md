# How mona works

## Four views of the same project

| View | What it records | Inspect it with |
| --- | --- | --- |
| **Intent** | Editable requests, destination paths, selections, and relationships | `mona.toml`, `mona diff` |
| **Snapshot** | A complete set of pinned input bytes, placements, Sources, and relationships for a defined scope | `mona list inputs.mona.json`, `mona snapshot compare A B` |
| **Workspace** | What exists at the configured paths, local verification, and mona's ownership and release records | `mona status`, `mona verify --offline` |
| **Upstream** | What an archive reports today for a previously adopted Source or selector | `mona upstream` |

An archive project or a URL is a **Source**. A pinned **Content** value describes the raw bytes, including compression, by SHA-256 and size. A **Logical Input** is one occurrence of those bytes in an analysis. Distinct inputs can share one Content object and still occupy distinct roles or paths. mona can reuse the acquired bytes while preserving each occurrence in the Snapshot and Dataset ID. A **Selection** names the files you want to work with. A **Binding** defines analysis roles and relationships such as mates, Runs within a Sample, or a genome with its annotation. Source observations such as filename-based mate roles remain available for review. Declare a Binding to record the relationship you intend to use.

The **Dataset ID** describes the Content and typed analysis relationships, including repeated occurrences. Changing the URL or placement alone preserves this ID. The **Snapshot ID** covers the whole definition, including Sources, paths, metadata, and selections. Use the Dataset ID to compare analysis inputs and the Snapshot ID to identify a particular recipe for restoring them.

## Resolving the set and pinning bytes

Archives can report the complete list of Runs before all files are available locally. That target list can be adopted as a Pending record. Each acquisition pins more bytes within the adopted set. A Snapshot is complete only when each included Logical Input has pinned Content. An explicitly chosen, fully pinned subset can have its own complete Snapshot. Carry the Pending record with its matching Intent and base Snapshot, if present, to keep the adopted set across machines. Known file sizes recorded at adoption remain in force during resume. Use a complete Snapshot with `restore`.

## What you have verified

**Available** means a workspace placement or a reusable source of bytes was found. **Verified** means mona measured the file against the pin. **Publicly restored and verified** means a separate run fetched and measured bytes with anonymous public Sources and without the project's private assets. A fast `mona status` uses local evidence. Run `mona verify --offline` to hash the placed files. Use `mona verify-public` to test anonymous acquisition.

## Changes and placements

- Edit the Intent or use `mona remove` to change what the project requests. Use `mona release` for an authorized workspace placement you want to remove while retaining the pin. Cache deletion has a separate recovery check.
- A **Source rebinding** changes where the exact pinned Content can be found. A **Content revision** changes the bytes and requires explicit authorization. Restore fills missing placements with pinned bytes. For a file whose bytes changed, use `repair` to keep the changed version at a backup path and restore a verified copy without revising the definition.
- Normal placement can use verified available Content. **Exact placement** requires the requested relative paths and verifies the byte equality of the result. Use a new target directory so prior analyses can keep their files.

Read [project schemas and identity](../reference/schemas.md) for the portable formats.
