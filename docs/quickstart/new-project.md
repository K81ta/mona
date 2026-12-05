# Author an analysis { #lock-inputs-for-an-analysis }

[Install mona](install.md), then start in an empty analysis directory. This exercise records the 5,400-byte compressed human mitochondrial FASTA from Ensembl release 116.

## Declare the reference

```sh
mkdir mt-analysis
cd mt-analysis
mona init
mona add reference --provider ensembl --species homo_sapiens \
  --release 116 --format fasta --file '*.dna.chromosome.MT.fa.gz' \
  --out refs/mt.fa.gz
```

`mona init` creates an empty `mona.toml`. The `add` command resolves the pattern to one archive member and records it at `refs/mt.fa.gz` without downloading the FASTA. If you skip `init`, `mona add` can create the first manifest itself.

## Install and lock the compressed bytes

```sh
mona install
mona lock
mona check
```

`mona install` places the compressed FASTA at its declared path. `mona lock` measures its size and SHA-256 there and writes `mona.lock`. The offline check reports `ok` when the file matches both measurements.

## Commit the files another checkout needs

Use your analysis code and environment definition if they already exist. For this exercise, create a script that prints the FASTA header and a requirements file that pins mona. Ignore the downloaded FASTA and commit the script, requirements, and both project files together.

```sh
printf '%s\n' 'gzip -dc refs/mt.fa.gz | head -n 1' > analysis.sh
printf '%s\n' 'mona-biodata==0.5.0' > requirements.txt
printf '%s\n' '/refs/mt.fa.gz' > .gitignore
git init
git add analysis.sh requirements.txt .gitignore mona.toml mona.lock
git commit -m "Record the Ensembl mitochondrial FASTA"
git rev-parse HEAD
```

Share the analysis repository URL and the commit identifier printed by Git. Another researcher can [reproduce that checkout](restore.md). To change the recorded inputs later, see [Working on a project](../guides/update-inputs.md).
