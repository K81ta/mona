# Working on a project { #update-a-locked-input }

Start with a separately supplied copy of a human mitochondrial FASTA, grow the set of inputs, then restore the committed revision in another checkout. The example uses Ensembl release 116, a synthetic sample sheet, and an archive inventory you will remove before sharing. Use a shell with Git, `curl`, Python, and [mona installed](../quickstart/install.md).

## Lock the first input

Create a project in an empty directory. Download the small release-specific FASTA with `curl` to simulate receiving a file separately from the project. The manifest will initially declare it as `local`.

```sh
mkdir mt-study
cd mt-study
mona init
git init

mt_url='https://ftp.ensembl.org/pub/release-116/fasta/homo_sapiens/dna/Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz'
mkdir -p refs
curl -fsSL "$mt_url" -o refs/mt.fa.gz
mona add local refs/mt.fa.gz
mona install
mona lock
mona check
```

The first install uses the file already at `refs/mt.fa.gz` and reports that there is no locked digest for it yet. `mona lock` measures the compressed bytes and writes their size and SHA-256 with the `local` recipe. `mona check` reports `ok` for the locked path.

## Grow the set of inputs

Register the public checksum inventory for this Ensembl distribution and a private sample sheet. You will supply the sample sheet separately. The `printf` command creates synthetic bytes for this exercise.

```sh
mona add url "${mt_url%/*}/CHECKSUMS" --out notes/ensembl-checksums.txt
mona add local samples/samples.tsv
mona check

mkdir -p samples
printf 'sample\tchromosome\nexample-01\tMT\n' > samples/samples.tsv
mona install
mona lock
mona check
```

Before the new lock, `mona check` verifies only `refs/mt.fa.gz` and succeeds even though the two new files are missing. `mona install` verifies the locked FASTA, fetches the inventory and reuses the supplied sample sheet. It reports that the new paths have no locked digests. After `mona lock`, the offline check verifies all three files.

## Change a path and remove a declaration { #refresh-an-input }

Edit `mona.toml`. Change the FASTA's `out` from `refs/mt.fa.gz` to `refs/human-mt.fa.gz` and keep its `local` source. Remove the entire `[[input]]` entry for `notes/ensembl-checksums.txt`. Keep the entry for `samples/samples.tsv`.

```sh
mv refs/mt.fa.gz refs/human-mt.fa.gz
mona lock
mona check
```

The new lock records the FASTA under its new path and drops the inventory record. The inventory file stays on disk. If you run ordinary `mona install` between editing the manifest and re-locking, the old paths are still in the lock and the command reports stale records before fetching anything.

Use the new FASTA path in the analysis script. This small script opens both inputs, and the environment file records the Python version it uses.

```sh
cat > analyse.py <<'PY'
import csv
import gzip

with gzip.open("refs/human-mt.fa.gz", "rt") as fasta:
    chromosome = next(fasta).split()[0].removeprefix(">")

with open("samples/samples.tsv", newline="") as samples:
    for sample in csv.DictReader(samples, delimiter="\t"):
        if sample["chromosome"] == chromosome:
            print(sample["sample"], chromosome, sep="\t")
PY

cat > environment.yml <<'YAML'
name: mt-study
channels:
  - conda-forge
dependencies:
  - python=3.11
YAML
python analyse.py
```

## Change the source while keeping the analysis paths

Publish the FASTA recipe without changing the installed file. In the `refs/human-mt.fa.gz` entry of `mona.toml`, replace `source = {kind = "local"}` with this source. Keep `out = "refs/human-mt.fa.gz"`.

```toml
source = { kind = "url", url = "https://ftp.ensembl.org/pub/release-116/fasta/homo_sapiens/dna/Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz" }
```

With the original file in place, record the changed recipe offline and then test the public source.

```sh
mona lock
mona install --verify-source --only refs/human-mt.fa.gz
```

`--verify-source` retrieves the entire remote file, compares the size and SHA-256 with the lock and discards the transfer. The installed FASTA and both project files stay unchanged. The private sample sheet remains `local` and is outside the selected verification.

The same sequence works for paired-end reads. Keep both analysis paths and replace each `local` source with its own concrete archive, run, format and member. Run `mona lock` followed by `mona install --verify-source --only fastq/sample_R1.fastq.gz --only fastq/sample_R2.fastq.gz`, using the actual `out` values. If an archive recompresses a mate, mona reports the mismatching path and keeps the installed files. A revision that requires the old bytes needs a public source for those exact compressed files. [Find the read source fields](../reference/manifest.md#select-sequencing-reads)

### Fetch different bytes for the next revision

If you want to adopt bytes from an edited recipe instead, move the existing file aside before running `mona install --from-manifest OUT`. This command uses only the named recipe without consulting the prior lock and reuses any file still at `OUT`. For several replacements, run it once per path. Then run `mona lock` with every declared input in place. This is an alternative to the same-bytes change above and is not needed for this exercise.

## Commit and restore in a fresh checkout

Keep the data files out of Git. Commit the analysis, its environment definition, and both project files.

```sh
printf '%s\n' '/refs/' '/notes/' '/samples/' > .gitignore
mona check
git add .gitignore analyse.py environment.yml mona.toml mona.lock
git commit -m "Record the mitochondrial analysis inputs"
```

Clone this revision into a new directory. For the exercise, copy only the synthetic private sheet from the author directory. For an actual handoff, obtain the exact private file separately.

```sh
git clone . ../mt-study-checkout
cd ../mt-study-checkout
mkdir -p samples
cp ../mt-study/samples/samples.tsv samples/samples.tsv
mona install
mona check
python analyse.py
```

`mona install` obtains the mitochondrial FASTA at `refs/human-mt.fa.gz` and verifies both inputs against the lock. The offline check reports `ok` for both paths. The analysis prints the same tab-separated `example-01` and `MT` values as before. [Reproduce a checkout you receive](../quickstart/restore.md)

## Choose the command for the edit

| Change | Next step |
| --- | --- |
| Declare a new file or include more files from a study | Run `mona add`, supply any new `local` files, then run `mona install` and `mona lock`. Identical entries are reused. |
| Remove a declaration or rename `out` | Edit the manifest and move any renamed file. Run `mona lock` to replace the snapshot. |
| Publish the same bytes from a different source | Change the recipe, run `mona lock` in place, then run `mona install --verify-source --only OUT`. |
| Use different bytes from an edited recipe | Move the old copy aside, run `mona install --from-manifest OUT`, then run `mona lock` after all inputs are in place. |

[Read the installation comparisons](../reference/commands.md#restore-locked-files-and-obtain-new-files)
