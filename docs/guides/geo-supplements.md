# Acquire GEO supplementary files

A GEO series or sample can point to sequencing data and have its own supplementary tables, bundles, or processed data. Use `geo:` for linked sequencing Runs and `geo-supp:` for the files attached to a series or sample. For example, `GSE60450` has a series-level gene count table.

```sh
mona search geo-supp:GSE60450 --details
mona add geo-supp:GSE60450 --key supplements --member GSE60450_Lactation-GenewiseCounts.txt.gz --placement supplements
mona plan --request supplements --details
```

Use the exact member reported by the search. Only acquire it after reviewing the download and space estimates. A GEO archive bundle is pinned as a single file, with no automatic extraction or recompression. If an analysis instead needs extracted members, retain the archive Snapshot and declare the files used as separate inputs with their own provenance.
