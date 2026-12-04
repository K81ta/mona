# Get a genome or annotation

[Install mona v0.4.1](../quickstart/install.md), then choose a recipe. Start each example in a new directory. Reference searches print one TSV row per distribution member. The `file` column gives the value to copy into `--file`.

## Get a genome from an NCBI assembly { #ncbi-genome }

Use RefSeq for a versioned `GCF_` accession or GenBank for a versioned `GCA_` accession. Search the cattle assembly ARS-UCD2.0 and display the `assembly` and `file` columns.

```sh
mkdir cattle-reference
cd cattle-reference
mona init
mona search reference --provider ncbi_refseq --assembly GCF_002263795.3 \
  --format fasta | cut -f4,8
```

Select the genomic FASTA row.

<div class="mona-tsv" role="region" aria-label="Selected NCBI search row, assembly and file columns" tabindex="0" markdown="block">

```text
assembly	file
GCF_002263795.3	GCF_002263795.3_ARS-UCD2.0_genomic.fna.gz
```

</div>

Copy that filename into `--file`. Set `--out` to the path your analysis will use.

```sh
mona add reference --name genome --provider ncbi_refseq \
  --assembly GCF_002263795.3 --format fasta \
  --file 'GCF_002263795.3_ARS-UCD2.0_genomic.fna.gz' --out refs/genome.fa.gz
mona install --only genome
mona install --check --only genome
```

The lock records the selected filename as `member`. Installation creates the path below, and the offline check reports `ok` for it.

```text
refs/
└── genome.fa.gz
```

For a GenBank assembly, use `--provider ncbi_genbank` with its versioned `GCA_` accession and copy the filename returned by that search. For NCBI annotations, use `--format gtf` or `--format gff3` and copy both `annotation` and `file` into the registration filters.

## Get a chromosome from an Ensembl release { #ensembl-chromosome }

List the human FASTA members from Ensembl release 116.

```sh
mkdir ensembl-mt
cd ensembl-mt
mona init
mona search reference --provider ensembl --species homo_sapiens \
  --release 116 --format fasta
```

Select the GRCh38 mitochondrial row. Its `file` includes the directories within the distribution.

<div class="mona-tsv" role="region" aria-label="Selected Ensembl mitochondrial search row, tab separated" tabindex="0" markdown="block">

```text
provider	species	taxon	assembly	release	annotation	format	file
ensembl	homo_sapiens	9606	GRCh38	116	116	fasta	fasta/homo_sapiens/dna/Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz
```

</div>

```sh
mona add reference --name mt --provider ensembl --species homo_sapiens \
  --release 116 --format fasta \
  --file 'fasta/homo_sapiens/dna/Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz' \
  --out refs/mt.fa.gz
mona install --pin --only mt
mona install --check --only mt
```

The lock records the selected `file` as `member` and the destination as `path`.

```text
refs/
└── mt.fa.gz
```

On first acquisition, mona checks Ensembl's BSD sum and pins the SHA-256 of the compressed FASTA. The check prints `mt`, `refs/mt.fa.gz`, `ok`, and its digest. The glob in the [tagged manifest](https://github.com/K81ta/mona/blob/v0.4.0/examples/mt/mona.toml) selects this same member.

## Get a GENCODE gene annotation { #gencode-gtf }

Search GENCODE's human release 46. Read the `assembly` and `file` columns to choose the basic annotation for GRCh38.p14.

```sh
mkdir human-annotation
cd human-annotation
mona init
mona search reference --provider gencode --species human --release 46 \
  --format gtf | cut -f4,8
```

<div class="mona-tsv" role="region" aria-label="Selected GENCODE search row, assembly and file columns" tabindex="0" markdown="block">

```text
assembly	file
GRCh38.p14	gencode.v46.basic.annotation.gtf.gz
```

</div>

```sh
mona add reference --name genes --provider gencode --species human \
  --release 46 --format gtf --file 'gencode.v46.basic.annotation.gtf.gz'
mona install --only genes
mona install --check --only genes
```

With default placement, the distribution member keeps its filename under `data/genes/`.

```text
data/
└── genes/
    └── gencode.v46.basic.annotation.gtf.gz
```

The `ok` row verifies GENCODE's published MD5. [Find supported reference sources](../reference/supported-data.md#reference-formats)
