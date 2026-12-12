# mona 0.8.0 release notes (draft)

mona 0.8.0 pins the exact files a research workflow opens. Declare data in `mona.toml`, acquire and verify it with the CLI, and share a standalone Snapshot of the sources, paths, digests, and relationships. This draft has no release date.

## Acquisition and reproducibility

- Use `init`, `add`, and `sync` to start or `restore SNAPSHOT` to reproduce an existing definition. Plan transfer and space needs before acquiring large inputs.
- Inspect and acquire from ENA, SRA, GEO, NCBI GenBank and RefSeq, Ensembl, GENCODE, Zenodo, direct URLs, and local files. GEO supplementary files and linked sequencing Runs have distinct selectors.
- Verify a shared definition against an expected Snapshot ID. Repair a modified workspace file from verified bytes while saving the changed copy at the backup path you name.
- Adopt files where they are, including supported nf-core/fetchngs output trees. Preserve evidence about what can be recovered from a public Source and what must be provided separately.
- Adopt a target set for staged acquisition, carry its Pending record to another environment, and pin a fully acquired subset for a pilot analysis.
- Define Selection membership separately from typed relationships, preserve exact analysis placements, and export normalized JSON or TSV.

## Reuse and collaboration

- Reuse verified bytes from the workspace, private cache, registrations, or shared pools. Use explicit transfer limits, offline restoration, and release of authorized workspace placements.
- Import part of another Snapshot or a pinned Git definition and review upstream and local changes with a three-way comparison. Browse curated examples with `mona catalog`.
- Rebind unpublished Content to public Sources, independently verify anonymous recovery, and export a verification report.
- Ask for `mona.cli/1` JSON to obtain stable operation results, diagnostics, and paginated detail. Save the complete result when you need to page through its diagnostics and committed changes later. JSON consumers receive an explicit interruption diagnostic on SIGINT. Snapshot identity and Dataset identity answer different reproducibility questions.

See the [Quickstart](../getting-started/index.md) and [CLI reference](../reference/cli.md) for executable workflows. The package name is `mona-biodata` and the CLI entry point is `mona`. Schema identifiers use their own version numbers.
