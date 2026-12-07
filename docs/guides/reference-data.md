# References and annotations

Search and register versioned genome assemblies, chromosome sequences, and gene annotations from NCBI, Ensembl, and GENCODE.

## Supported reference providers

| Provider | Key CLI filters | Notes |
| --- | --- | --- |
| `ncbi_refseq` | `--assembly GCF_...` | Supports `--annotation` to pin a specific RefSeq annotation release |
| `ncbi_genbank` | `--assembly GCA_...` | Versioned GenBank assembly sequence and assembly-bundled annotations |
| `ensembl` | `--release` (`116` or `YYYY-MM`), `--species`, `--assembly` | Omitting `--release` searches the latest calendar release |
| `gencode` | `--species` (`human` or `mouse`), `--release` (`46`, `M36`) | Human and mouse gene annotations and reference sequences |

Run `mona search reference` to inspect available distributions and copy the exact `file` value into `mona add reference --file` (repeatable for globs or multiple members). Use `--out` to map a single file to a custom path, or `--out-dir` to preserve member paths under a directory.

## Get a genome from an NCBI assembly

Search RefSeq FASTA files for `GCF_002263795.3` (cattle ARS-UCD2.0):

```sh
mona search reference --provider ncbi_refseq --assembly GCF_002263795.3 --format fasta
```

Copy the matching `file` value (`GCF_002263795.3_ARS-UCD2.0_genomic.fna.gz`) and register it at `refs/genome.fa.gz`:

```sh
mona add reference --provider ncbi_refseq --assembly GCF_002263795.3 \
  --format fasta --file 'GCF_002263795.3_ARS-UCD2.0_genomic.fna.gz' \
  --out refs/genome.fa.gz
```

For a GenBank assembly, use `--provider ncbi_genbank` with a versioned `GCA_` accession. To pin a RefSeq gene annotation, search with `--format gtf` or `--format gff3` and pass the selected row's `annotation` and `file` values to `--annotation` and `--file`.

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
mona search reference --provider gencode --species human --release 46 --format gtf
```

Register the basic annotation under `refs/genes` (which places the file at `refs/genes/gencode.v46.basic.annotation.gtf.gz`):

```sh
mona add reference --provider gencode --species human --assembly GRCh38.p14 \
  --release 46 --format gtf --file 'gencode.v46.basic.annotation.gtf.gz' \
  --out-dir refs/genes
```

After registering selections, run `mona fetch` and `mona lock` to download and pin them. See [Project file schemas](../reference/schemas.md) for the recorded reference fields.
