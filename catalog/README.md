# Official catalog

The catalog contains portable mona Snapshots for small public distributions. Each Snapshot pins the exact distributed bytes by size and SHA-256 and includes citations and terms of use. The index records the distribution name, version, source, and combined payload size.

| Key | Distribution and scope |
| --- | --- |
| `tutorial` | UCSC hg38 mitochondrial chromosome in compressed FASTA |
| `human-mitochondrion` | Human revised Cambridge Reference Sequence in RefSeq FASTA |
| `mouse-mitochondrion` | UCSC mm39 mitochondrial chromosome in compressed FASTA |
| `yeast-mitochondrion` | UCSC sacCer3 S288C mitochondrial chromosome in compressed FASTA |
| `mouse-rnaseq-1000` | Galaxy Training Network subset of 1,000 public RNA-seq reads from SRR1552444 |
| `fission-yeast-supplement` | Royal Society Figshare Supplementary Table S1, version 1 |
| `yeast-mitochondrial-reference` | S288C RefSeq mitochondrial FASTA and GFF3 linked as a ReferenceSet |

The three reference species entries and the mitochondrial ReferenceSet cover mitochondrial chromosomes only. The RNA-seq teaching subset contains one file from the deposited training collection.

```sh
mona catalog list
mona catalog show tutorial
mona catalog snapshot tutorial
mona restore tutorial.mona.json --max-download-bytes 5549
```

You can pass any Snapshot in this directory directly to `mona restore`. To verify that the pinned bytes still match the public distribution, run `mona verify-public tutorial.mona.json --max-download-bytes 5549`. Consult the source terms and credit the contributors if you use their data.

## Release smoke test

Run `python scripts/smoke-catalog.py` with the installed `mona` executable on `PATH`. The script uses a fresh temporary workspace and cache configuration. It invokes `restore` and independently invokes `verify-public` for every entry under the corresponding pinned byte budget. It enforces a total payload limit of 1 MiB, compares materialized file bytes to their Snapshot pins, and emits the measured payload bytes as JSON lines. The catalog and ordinary CI can be used without contacting the public distributors.

The recorded run with mona 0.8.0 verified all eight files across seven Snapshots. Each phase received 318,024 bytes, for a combined 636,048 bytes. The [JSON Lines receipt](live-verification.jsonl) records each Snapshot ID, transfer limit, received bytes, and SHA-256 verification result. Its final row identifies the tested version of mona and the time of the run.
