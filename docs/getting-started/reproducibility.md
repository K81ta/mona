# How mona reproduces a dataset

In the mitochondrial FASTA example, `mona.toml` specifies the Ensembl release and filename pattern. The lockfile records which archive file matched and the checksum mona uses to verify its contents.

| Stage | In the mitochondrial example | What to do with it |
| --- | --- | --- |
| Selection · `mona.toml` | Human, release 116, the mitochondrial FASTA | Edit the selection when the analysis needs different inputs. |
| Resolved files · `mona.lock` | The matching archive filename, source URL, destination and MD5 or SHA-256 | Share this file alongside the manifest to [restore the same inputs](../guides/reproduce-datasets.md). Review changes when you update a dataset. |
| Local data · `data/` | `mt/Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz` | Give this file to the analysis tool. |

`mona add` declares the input. `mona lock` pins its files. `mona install` checks that both files agree and installs from the recorded sources. For reads, the lock also captures the runs selected from a study, so later additions to the study do not silently expand the analysis.

During installation, mona verifies every selected file against its locked hash. The [lockfile](../reference/lockfile.md) records where to retrieve the data. If a source is no longer available, retrieving a missing file still requires access to a copy of that data.
