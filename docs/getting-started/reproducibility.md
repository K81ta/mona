# How mona reproduces a dataset

“Human mitochondrial DNA from Ensembl” leaves the release, FASTA, and exact archive bytes unspecified. A mona project records those choices with the analysis.

| Stage | In the mitochondrial example | When to use it |
| --- | --- | --- |
| Selection · `mona.toml` | Human, release 116, the mitochondrial FASTA | Edit the declaration when the analysis needs different inputs. |
| Selected files · `mona.lock` | The archive member, project-relative destination, and content digest once pinned | Commit with the manifest to [reproduce the dataset](../guides/reproduce-a-dataset.md). |
| Installed data | The compressed file at `refs/mt.fa.gz` | Pass the file to the analysis tool. |

Use `mona search` to inspect available files and `mona add` to record the selection in both project files. Run `mona lock` after a manual edit. Those commands only use metadata for remote files. The lock stores a published MD5 or SHA-256 when the source supplies one. For each remaining remote file, `mona install --pin` verifies the first complete source transfer and saves its SHA-256 before publishing the file.

When the lock contains a digest for every file, plain `mona install` uses the recorded paths, members, and digests without changing the lock. A study can gain runs upstream without changing the locked run list. Installed files retain the published archive bytes, including compression.

The [lockfile](../reference/lockfile.md) records file identities and paths, while upstream archives control retention. Installation fails if a missing file's locked bytes are unavailable or if the bytes at its destination conflict with the lock. Supply local inputs separately at their declared paths.
