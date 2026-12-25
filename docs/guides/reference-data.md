# Work with reference datasets

Choose an assembly, provider, annotation release, and exact file member. Keep a stable request key for each analysis input so you can review revisions against the adopted data. A manifest can use versioned NCBI assembly accessions, Ensembl species and release, or GENCODE releases. Start with a small metadata lookup.

```sh
mona search gencode:46 --member gencode.v46.annotation.gtf.gz --details
mona add gencode:46 --key genome --member GRCh38.primary_assembly.genome.fa.gz \
  --output reference/genome.fa.gz
mona add gencode:46 --key annotation --member gencode.v46.annotation.gtf.gz \
  --output reference/genes.gtf.gz
mona bind set reference ReferenceSet genome=request:genome annotation=request:annotation
mona plan --reference-set reference --details
```

Review the matching members, release, assembly, and transfer and storage estimates before `mona sync --reference-set reference --max-download-bytes "$approved_bytes"`. GENCODE can report a checksum without a byte count. If the plan shows an unknown size, obtain that information from the provider or intentionally use `--allow-unknown-size` within a reviewed payload cap. Expand a ReferenceSet with auxiliary files (such as indices) using their actual roles. Include all required members when materializing it.

For a revision, save a Snapshot, edit the two existing declarations, and preview with `mona plan --operation update --reference-set reference --details`. Use a new placement directory and explicitly approve changed Content. The [update guide](reuse-and-update.md) shows the commands. Visit [archive limits](../reference/providers.md) for accession forms and known inventory constraints.
