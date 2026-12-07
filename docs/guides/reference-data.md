# References and annotations

Search and register versioned genome assemblies, chromosome sequences, and gene annotations from NCBI, Ensembl, and GENCODE.

## Supported reference providers

| Provider | Source | Notes |
| --- | --- | --- |
| `ncbi_refseq` | `refseq:<GCF>[@<ANNOTATION>]` | The optional annotation pins a specific RefSeq annotation release |
| `ncbi_genbank` | `genbank:<GCA>` | Versioned GenBank assembly sequence and assembly-bundled annotations |
| `ensembl` | `ensembl:<REL>/<SPECIES>[/<ASM>]` or `ensembl:<YYYY-MM>/<ACC>[/<PROV>/<BUILD>]` | Numbered and integrated releases |
| `gencode` | `gencode:<REL>` (`46`, `M36`) | Human and mouse gene annotations and reference sequences |

Run `mona search` with a reference source, then copy the row's `source` into `mona add` and its `file` into `--file`. Use `--glob` for patterns, `--out` to map a single file to a custom path, or `--out-dir` to preserve member paths under a directory.

## Get a genome from an NCBI assembly

Search RefSeq FASTA files for `GCF_002263795.3` (cattle ARS-UCD2.0):

```sh
mona search refseq:GCF_002263795.3 --glob '*.fna.gz'
```

Copy the matching `file` value (`GCF_002263795.3_ARS-UCD2.0_genomic.fna.gz`) and register it at `refs/genome.fa.gz`:

```sh
mona add refseq:GCF_002263795.3 \
  --file 'GCF_002263795.3_ARS-UCD2.0_genomic.fna.gz' \
  --out refs/genome.fa.gz
```

For a GenBank assembly, use `genbank:<GCA>` with a versioned `GCA_` accession. To pin a RefSeq gene annotation, search with `--glob '*.gtf.gz'` or `--glob '*.gff.gz'` and pass the selected row's `source` and `file` to `mona add`.

## Get a chromosome from an Ensembl release

Search human FASTA members in Ensembl numbered release `116`:

```sh
mona search ensembl:116/homo_sapiens --glob '*.fa.gz'
```

Select the GRCh38 mitochondrial FASTA using the full `file` path within the distribution:

<div class="mona-tsv" role="region" aria-label="Selected Ensembl mitochondrial search row, tab separated" tabindex="0" markdown="block">

```text
provider	species	taxon	assembly	release	annotation	format	file	source
ensembl	homo_sapiens	9606	GRCh38.p14	116	116	fasta	fasta/homo_sapiens/dna/Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz	ensembl:116/homo_sapiens/GRCh38.p14
```

</div>

```sh
mona add ensembl:116/homo_sapiens/GRCh38.p14 \
  --file 'fasta/homo_sapiens/dna/Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz' \
  --out refs/mt.fa.gz
```

## Get a GENCODE gene annotation

Search GENCODE human release `46` (`GRCh38.p14`) for GTF files:

```sh
mona search gencode:46 --glob '*.gtf.gz'
```

Register the basic annotation under `refs/genes` (which places the file at `refs/genes/gencode.v46.basic.annotation.gtf.gz`):

```sh
mona add gencode:46 --file 'gencode.v46.basic.annotation.gtf.gz' \
  --out-dir refs/genes
```

After registering selections, run `mona sync` to download and pin them. See [Project file schemas](../reference/schemas.md) for the recorded reference fields.
