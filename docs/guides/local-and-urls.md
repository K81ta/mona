# Register local files or download from a URL

Use [mona](../quickstart/install.md) to record the bytes of private and public inputs alongside your analysis code.

## Register local R1/R2 FASTQs { #local-fastq }

Start in a new analysis directory. Place the two files at the paths your code will read.

```sh
mkdir local-analysis
cd local-analysis
mkdir -p inputs
```

Copy your reads into `inputs/sample_R1.fastq.gz` and `inputs/sample_R2.fastq.gz`. To try the recipe without your own reads, create this small pair.

```sh
printf '@sample/1\nACGT\n+\nIIII\n' | gzip -n > inputs/sample_R1.fastq.gz
printf '@sample/2\nTGCA\n+\nIIII\n' | gzip -n > inputs/sample_R2.fastq.gz
```

Register, lock, and check the files.

```sh
mona add local inputs/sample_R1.fastq.gz inputs/sample_R2.fastq.gz
mona lock
mona check
```

Each path has its own `[[input]]` and its own lock record with `size_bytes` and `sha256`. The check reports `ok` for each file. Commit `mona.toml` and `mona.lock` with the analysis, and supply the files separately at those paths.

## Restore a public reference alongside private reads { #mixed-inputs }

Start in the `local-analysis` directory from the previous example. Register the Ensembl release 116 mitochondrial FASTA beside the already locked private reads.

```sh
mona add reference --provider ensembl --species homo_sapiens \
  --release 116 --format fasta --file '*.dna.chromosome.MT.fa.gz' \
  --out refs/mt.fa.gz
mona install
mona lock
mona check
```

Installation verifies the two local files against their lock records and fetches the new reference from its recipe. The next lock includes all three inputs.

```sh
git init
printf '%s\n' '/inputs/' '/refs/mt.fa.gz' >> .gitignore
git add .gitignore mona.toml mona.lock
git commit -m "Lock the public reference and the private read pair"
```

Clone the analysis, supply the reads through your storage channel, and restore the public reference. The `cp` command demonstrates the handoff on one machine.

```sh
git clone . ../mixed-checkout
cd ../mixed-checkout
mkdir inputs
cp ../local-analysis/inputs/sample_R1.fastq.gz ../local-analysis/inputs/sample_R2.fastq.gz inputs/
mona install
mona check
```

Expect `ok` for `refs/mt.fa.gz` and for both FASTQs.

## Download a file from a direct URL { #direct-url }

Record UCSC's hg38 chromosome sizes at `refs/hg38.chrom.sizes`. Use the digest for `hg38.chrom.sizes` from the published inventory. [UCSC chromosome sizes](https://hgdownload.soe.ucsc.edu/goldenPath/hg38/bigZips/hg38.chrom.sizes) · [UCSC MD5 inventory](https://hgdownload.soe.ucsc.edu/goldenPath/hg38/bigZips/md5sum.txt)

```sh
mkdir chromosome-sizes
cd chromosome-sizes
mona add url https://hgdownload.soe.ucsc.edu/goldenPath/hg38/bigZips/hg38.chrom.sizes \
  --out refs/hg38.chrom.sizes \
  --checksum md5:c42e9f75fff906c6a7143cb2fac86602
mona install
mona lock
mona check --only refs/hg38.chrom.sizes
```

Installation checks the transfer against the declared MD5 and places it at `refs/hg38.chrom.sizes`. Locking measures the SHA-256 of the resulting file. The offline check compares the file against that SHA-256 and size. If you have no published digest, omit `--checksum`, then install and lock the measured bytes the same way.
