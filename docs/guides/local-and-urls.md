# Register local files or download from a URL

Use [mona v0.4.0](../quickstart/install.md) to keep the identities of private and public inputs with your analysis code.

## Register local R1/R2 FASTQs { #local-fastq }

Start in a new analysis directory. Place the two files at the paths your code will read.

```sh
mkdir local-analysis
cd local-analysis
mona init
mkdir -p inputs
```

Copy your reads into `inputs/sample_R1.fastq.gz` and `inputs/sample_R2.fastq.gz`. To try the recipe in an empty directory, create this small pair.

```sh
printf '@sample/1\nACGT\n+\nIIII\n' | gzip -n > inputs/sample_R1.fastq.gz
printf '@sample/2\nTGCA\n+\nIIII\n' | gzip -n > inputs/sample_R2.fastq.gz
```

Register the files under one name and check them offline. The excerpt shows the first three output columns.

```sh
mona add local inputs/sample_R1.fastq.gz inputs/sample_R2.fastq.gz --name sample
mona install --check --only sample
```

<div class="mona-tsv" role="region" aria-label="First three columns of local verification output" tabindex="0" markdown="block">

```text
name	path	status
sample	inputs/sample_R1.fastq.gz	ok
sample	inputs/sample_R2.fastq.gz	ok
```

</div>

Read the full `checksum` column in your terminal. Each entry in `local.sample.paths` has its own `files[]` record with `path`, `size_bytes` and a `local-measurement` SHA-256. Registration and verification use the same two paths.

```text
inputs/
├── sample_R1.fastq.gz
└── sample_R2.fastq.gz
```

Commit `mona.toml` and `mona.lock` with the analysis, and supply the two files separately at those paths.

## Restore a public reference alongside private reads { #mixed-inputs }

For an independent example, start with two gzipped FASTQs named `sample_R1.fastq.gz` and `sample_R2.fastq.gz` in your current directory. Use the [small pair above](#local-fastq) if you want example reads. From the directory containing the pair, create an author checkout.

```sh
mkdir mixed-author
cd mixed-author
example=https://raw.githubusercontent.com/K81ta/mona/v0.4.0/examples/mt
curl -fsSLO "$example/mona.toml"
curl -fsSLO "$example/mona.lock"
mkdir inputs
cp ../sample_R1.fastq.gz ../sample_R2.fastq.gz inputs/
mona add local inputs/sample_R1.fastq.gz inputs/sample_R2.fastq.gz --name sample
git init
git add mona.toml mona.lock
git commit -m "Pin the public reference and the local read pair"
```

Restore just the public reference in a second checkout. Then supply the reads through your storage channel. The `cp` command demonstrates this handoff on one machine.

```sh
git clone . ../mixed-checkout
cd ../mixed-checkout
mona install --only mt
mkdir inputs
cp ../mixed-author/inputs/sample_R1.fastq.gz ../mixed-author/inputs/sample_R2.fastq.gz inputs/
mona install --check
```

Expect `ok` for `refs/mt.fa.gz` and for both FASTQs. The public file came from Ensembl. The two local files came from the author.

## Download a file from a direct URL { #direct-url }

Pin UCSC's hg38 chromosome sizes at `refs/hg38.chrom.sizes`. Copy the digest for `hg38.chrom.sizes` from the published checksum inventory. [UCSC chromosome sizes](https://hgdownload.soe.ucsc.edu/goldenPath/hg38/bigZips/hg38.chrom.sizes) · [UCSC MD5 inventory](https://hgdownload.soe.ucsc.edu/goldenPath/hg38/bigZips/md5sum.txt)

```sh
mkdir chromosome-sizes
cd chromosome-sizes
mona init
mona add url https://hgdownload.soe.ucsc.edu/goldenPath/hg38/bigZips/hg38.chrom.sizes \
  --name sizes --out refs/hg38.chrom.sizes \
  --checksum md5:c42e9f75fff906c6a7143cb2fac86602
mona install --only sizes
mona install --check --only sizes
```

<div class="mona-tsv" role="region" aria-label="Chromosome sizes verification output, tab separated" tabindex="0" markdown="block">

```text
name	path	status	checksum
sizes	refs/hg38.chrom.sizes	ok	md5:c42e9f75fff906c6a7143cb2fac86602
```

</div>

Installation places the file at the path from `url.sizes.out`.

```text
refs/
└── hg38.chrom.sizes
```

Read `user-declared` in `checksum_source` because you supplied the expected MD5 at registration. For a URL with no published or declared digest, omit `--checksum`, run `mona install --pin --only sizes` on the first transfer, and commit the resulting SHA-256 with the manifest.
