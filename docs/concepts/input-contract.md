# The input contract

An analysis opens files at paths such as `refs/mt.fa.gz`. mona records where those files come from and which bytes belong to an analysis revision. Commit `mona.toml` and `mona.lock` with the code and software environment definition. Share separately supplied files through the appropriate channel.

## One path connects the recipe and the bytes

For the mitochondrial example, `out = "refs/mt.fa.gz"` names the exact file the script opens. Its `source` in `mona.toml` gives the recipe, such as the mitochondrial FASTA member of Ensembl release 116. The `mona.lock` record at `files["refs/mt.fa.gz"]` stores that source and the byte size and SHA-256 measured on disk. mona hashes the compressed FASTA itself, including the gzip wrapper.

`mona.toml` describes what to put where, and `mona.lock` records the source and bytes accepted at that path. The file at `out` is the actual analysis input. It can be missing or differ from the lock. Two destinations may use the same source, but each destination must be a distinct, project-relative file path. [Read the project file schemas](../reference/manifest.md)

mona keeps all persistent project state in the two project files and the inputs on disk. It requires no hidden project database or shared cache. You can lock a file placed by hand and verify a copy from another machine offline.

```text
Source selection                  ── add ─────▶ mona.toml
mona.toml + matching lock records ── install ─▶ files at out
mona.toml + files at out          ── lock ────▶ mona.lock
mona.lock + files at locked paths ── check ───▶ status per out
```

| Command | `mona.toml` | `mona.lock` | Files and network |
| --- | --- | --- | --- |
| `init` | Write an empty manifest in the current directory | — | No data access |
| `add` | Write one recipe per selected file | — | Query public archive metadata for reads and references. Transfer no dataset bytes. |
| `install` | Read the declared recipes | Read matching sources, sizes, and digests when a lock exists | Reuse installed files and fetch missing remote files. Supply missing `local` files separately. |
| `lock` | Read all entries | Write the complete snapshot after every measurement succeeds | Read every declared file on disk without network access. |
| `check` | — | Read the lock and select records | Verify only the selected locked files on disk without network access. |

## What changes between revisions

Suppose the FASTA at `refs/mt.fa.gz` matches its lock record. Before the next `mona lock`, the same edit can give different results from ordinary `install` and offline `check`.

| Edit | `mona install` | `mona check` |
| --- | --- | --- |
| Declare a second remote file, still missing on disk. | Verify the FASTA and fetch the new file from its recipe. Report that the new path has no locked digest. | Check only the FASTA and exit `0`. The second path first enters the lock when you run `mona lock`. |
| Change the FASTA's source or remove its declaration. Keep the FASTA on disk. | Stop before transfer because the lock still contains the previous recipe. Even `--only` for another file triggers this comparison. | Check the FASTA against the existing lock and exit `0`. |
| Remove the FASTA from disk while its original declaration and lock still agree. | Fetch the missing FASTA from its remote source and verify its bytes before placing it. | Report `missing` and exit `1` until the file is restored. |

### Publish the existing bytes

To publish an input previously supplied as `local`, keep `out` and the installed file intact, replace `source` with the concrete public recipe, and run `mona lock` offline. `mona install --verify-source --only OUT` streams the remote file, compares its size and SHA-256 with the new lock, and discards the transfer. Repeat `--only` to select both mates of a paired-end run. The installed files and both project files stay unchanged.

A recompressed FASTQ can contain the same reads and still differ in size or SHA-256. To restore the original analysis revision, choose a source that serves its original compressed bytes.

### Adopt replacement bytes in a new revision

For a revision that adopts different bytes, `mona install --from-manifest OUT` uses the recipe for one path without consulting its old lock. It reuses an existing file and fetches a missing remote file. The lock changes only when you run `mona lock`. [Work through the edits in one project](../guides/update-inputs.md)

## Where other tools fit

| Tool | Job |
| --- | --- |
| Git | Version the analysis code, environment definition, manifest and lock together. |
| Pixi or Conda | Specify and install the software environment. |
| Snakemake or Nextflow | Run the analysis steps that consume the inputs and produce outputs. |
| Git LFS | Track large files through Git pointers and separate object storage. |
| DVC | Version data and artifacts against storage remotes and optionally track pipeline stages. |
| mona | Record concrete external recipes and measured file identities, then restore or verify inputs at their declared paths. |
