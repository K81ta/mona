# How mona reproduces a dataset

Suppose a methods section says “human mitochondrial DNA from Ensembl.” A collaborator still needs to know which release, which FASTA and which exact archive bytes. A mona project carries those decisions with the analysis.

| Stage | In the mitochondrial example | What to do with it |
| --- | --- | --- |
| Selection · `mona.toml` | Human, release 116, the mitochondrial FASTA | Edit the selection when the analysis needs different inputs. |
| Resolved files · `mona.lock` | The matching archive filename, source URL, destination and MD5 or SHA-256 | Share this file alongside the manifest. Review changes when you update a dataset. |
| Local data · `data/` | `mt/Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz` | Give this file to the analysis tool. |

`mona add` declares the input. `mona lock` pins its files. `mona install` checks that both files agree and installs from the recorded sources. For reads, the lock also captures the runs selected from a study, so later additions to the study do not silently expand the analysis.

During installation, mona verifies every selected file against its locked hash. The lock records where to retrieve the data. If a source is no longer available, retrieving a missing file still requires access to a copy of that data.

[Try the mitochondrial example](first-dataset.md) · [Reproduce or update a shared project](../guides/shared-project.md) · [Lockfile and metadata cache](../reference/lockfile.md)
