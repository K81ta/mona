# Work with sequencing reads

Start with metadata for your Run, Experiment, Study, BioProject, BioSample, or GEO series/sample. For example, `SRR1039508` denotes a Run.

```sh
mona search reads:SRR1039508 --details
mona add reads:SRR1039508 --key reads --placement fastq
mona plan --request reads --details
```

`mona search` acquires metadata only. Review the members, known sizes, and distribution name before running `mona sync --request reads --max-download-bytes "$approved_bytes"`, where `approved_bytes` is the cap you chose from the plan. For explicit ENA lookup, use `mona search reads:SRR1039508 --provider ena --details` or `mona search ena:SRR1039508 --details`. A bare accession also accepts `--provider ena` or `--provider ncbi`. Use `--distribution ena_fastq`, `--distribution submitted`, or `--distribution sra` when the selected provider offers that representation. Archive-generated and submitted files can contain different exact bytes.

With a broad selector, `--run`, `--sample`, `--member`, `--include`, and `--exclude` restrict the request before adoption. A later operation such as `mona sync --run ACCESSION` selects files from the resolved set for that operation. Inspect `library_layout`, `read_role`, `read_role_basis`, and the pairing evidence in detailed search output. Use the archive observations to review the actual files and declare the analysis roles with Bindings.

```sh
mona list --output tables
```

Combine `inputs.tsv`, `sources.tsv`, `source_metadata.tsv`, and `binding_edges.tsv` by their identifiers. For all known GEO origins, join `source_geo_origins.tsv` on `logical_input_id` and `source_index`. If evidence for mates or Samples is incomplete, keep the relationship unresolved until you can validate it. A filename pattern or a shared BioProject alone cannot establish that two FASTQs form a pair or belong to one biological replicate. Declare biological groups explicitly with [Selections and Bindings](analysis-inputs.md).

See [archive limitations](../reference/providers.md) for distributions and metadata behavior.
