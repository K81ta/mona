# References and annotations { #get-a-genome-or-annotation }

Start with the assembly your analysis expects. For a gene annotation, also choose its provider and release. An assembly identifies the reference sequence, while the annotation release identifies the gene models distributed for that assembly. A release can offer several members, such as chromosome FASTAs, a complete FASTA, or basic and comprehensive GTFs.

Use `mona search reference` to identify the distribution and copy the exact `file` value into `mona add reference --file`. If you use patterns, quote them and repeat `--file` for multiple selections. Each pattern must match a member, and a registration selects one distribution. Use `--out` for one exact analysis path, or `--out-dir` to keep the member paths for a selection. [Supported reference sources](../reference/supported-data.md#reference-formats) · [Reference source fields](../reference/manifest.md#reference-selectors)

## Get a genome from an NCBI assembly { #ncbi-genome }

Use RefSeq with a versioned `GCF_` accession or GenBank with a versioned `GCA_` accession. Keep the suffix after the dot to distinguish revisions. Search for FASTA members of the cattle assembly ARS-UCD2.0.

```sh
mona search reference --provider ncbi_refseq --assembly GCF_002263795.3 \
  --format fasta | cut -f4,8
```

Select the genomic FASTA and copy its filename.

<div class="mona-tsv" role="region" aria-label="Selected NCBI search row, assembly and file columns" tabindex="0" markdown="block">

```text
assembly	file
GCF_002263795.3	GCF_002263795.3_ARS-UCD2.0_genomic.fna.gz
```

</div>

```sh
mona add reference --provider ncbi_refseq --assembly GCF_002263795.3 \
  --format fasta --file 'GCF_002263795.3_ARS-UCD2.0_genomic.fna.gz' \
  --out refs/genome.fa.gz
```

For a GenBank assembly, use `--provider ncbi_genbank` and copy the member from the corresponding `GCA_` distribution. To select an NCBI annotation, search the same assembly with `--format gtf` or `--format gff3`, then pass the selected row's `annotation` and `file` values to `--annotation` and `--file`.

## Get a chromosome from an Ensembl release { #ensembl-chromosome }

Choose the numbered or calendar release used by your analysis. This search lists human FASTA members in numbered release 116.

```sh
mona search reference --provider ensembl --species homo_sapiens \
  --release 116 --format fasta
```

Select the GRCh38 mitochondrial FASTA. The `file` value includes its directories within the distribution.

<div class="mona-tsv" role="region" aria-label="Selected Ensembl mitochondrial search row, tab separated" tabindex="0" markdown="block">

```text
provider	species	taxon	assembly	release	annotation	format	file
ensembl	homo_sapiens	9606	GRCh38	116	116	fasta	fasta/homo_sapiens/dna/Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz
```

</div>

```sh
mona add reference --provider ensembl --species homo_sapiens --assembly GRCh38 \
  --release 116 --format fasta \
  --file 'fasta/homo_sapiens/dna/Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz' \
  --out refs/mt.fa.gz
```

Installation supplies the compressed FASTA at `refs/mt.fa.gz`. The recipe keeps the original distribution member separately from that path.

## Get a GENCODE gene annotation { #gencode-gtf }

Choose the human or mouse release that matches your reference assembly. For human release 46, choose GRCh38.p14. Pick the basic GTF for its reduced transcript set or select the comprehensive GTF when your analysis needs the complete annotation.

```sh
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
mona add reference --provider gencode --species human --assembly GRCh38.p14 \
  --release 46 --format gtf --file 'gencode.v46.basic.annotation.gtf.gz' \
  --out-dir refs/genes
```

With `--out-dir refs/genes`, the member keeps its filename at `refs/genes/gencode.v46.basic.annotation.gtf.gz`.

After registering your selections, use `mona install` to obtain them and `mona lock` to record their sizes and SHA-256. For a compressed input, the lock describes the compressed bytes at `out`. [Work through the project workflow](update-inputs.md)
