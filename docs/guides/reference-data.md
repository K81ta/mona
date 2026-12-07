# References and annotations

Search and register versioned genome assemblies, chromosome sequences, and gene annotations from NCBI, Ensembl, and GENCODE.

## Supported reference providers

| Provider | Versioned selector | Optional fields |
| --- | --- | --- |
| `ncbi_refseq` | `GCF_` versioned assembly accession (e.g. `GCF_002263795.3`) | `annotation` to select a specific annotation distribution |
| `ncbi_genbank` | `GCA_` versioned assembly accession (e.g. `GCA_000001405.29`) | `annotation` to select a specific annotation distribution |
| `ensembl` | Numbered release (e.g. `116`) with `species` and `assembly`, or calendar release (`YYYY-MM`) with `assembly`, `annotation_provider`, and `build` | — |
| `gencode` | Human or mouse release (e.g. `46`, `M36`) | — |

Run `mona search reference` to inspect available distributions and copy the exact `file` value into `mona add reference --file` (repeatable for globs or multiple members). Use `--out` to map a single file to a custom path, or `--out-dir` to preserve member paths under a directory.

## Get a genome from an NCBI assembly

Search FASTA members of the cattle assembly ARS-UCD2.0 (`GCF_002263795.3`) using `--provider ncbi_refseq` and keep the version suffix after the dot:

```sh
mona search reference --provider ncbi_refseq --assembly GCF_002263795.3 \
  --format fasta | cut -f4,8
```

<div class="mona-tsv" role="region" aria-label="Selected NCBI search row, assembly and file columns" tabindex="0" markdown="block">

```text
assembly	file
GCF_002263795.3	GCF_002263795.3_ARS-UCD2.0_genomic.fna.gz
```

</div>

Register the genomic FASTA at `refs/genome.fa.gz`:

```sh
mona add reference --provider ncbi_refseq --assembly GCF_002263795.3 \
  --format fasta --file 'GCF_002263795.3_ARS-UCD2.0_genomic.fna.gz' \
  --out refs/genome.fa.gz
```

For a GenBank assembly, pass `--provider ncbi_genbank` with a versioned `GCA_` accession; to register an NCBI gene annotation, search with `--format gtf` or `--format gff3` and pass the selected row's `annotation` and `file` values to `--annotation` and `--file`.

## Get a chromosome from an Ensembl release

Search human FASTA members in Ensembl numbered release `116`:

```sh
mona search reference --provider ensembl --species homo_sapiens \
  --release 116 --format fasta
```

Select the GRCh38 mitochondrial FASTA using the full `file` path within the distribution:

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

## Get a GENCODE gene annotation

Search GENCODE human release `46` (`GRCh38.p14`) for GTF files:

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

Register the basic annotation under `refs/genes` (which places the file at `refs/genes/gencode.v46.basic.annotation.gtf.gz`):

```sh
mona add reference --provider gencode --species human --assembly GRCh38.p14 \
  --release 46 --format gtf --file 'gencode.v46.basic.annotation.gtf.gz' \
  --out-dir refs/genes
```

## Fetch and lock

Download the registered reference files and write their sizes and SHA-256 digests to `mona.lock`:

```sh
mona fetch
mona lock
```

See [Project file schemas](../reference/schemas.md) for the exact reference fields recorded in `mona.toml` and `mona.lock`.
