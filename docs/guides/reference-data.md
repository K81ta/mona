# Get a reference genome or annotation

Choose the recipe that matches the identifier you already have. Search from any directory. Run `mona add` in a project with `mona.toml` (use `mona init` for a new project).

## I have an NCBI assembly accession

Use `ncbi_refseq` for a versioned `GCF_` accession or `ncbi_genbank` for a versioned `GCA_` accession. For example, list genomic FASTA files for the ARS-UCD2.0 cattle assembly and register its genomic sequence.

```sh
mona search reference --provider ncbi_refseq --assembly GCF_002263795.3 --format fasta
mona add reference --name genome --provider ncbi_refseq --assembly GCF_002263795.3 \
  --format fasta --file 'GCF_002263795.3_ARS-UCD2.0_genomic.fna.gz' --out refs/genome.fa.gz
```

For an annotation, search the same assembly with `--format gtf` or `--format gff3`. Copy the matching `annotation` and `file` values into `--annotation` and `--file` when registering. [NCBI release and assembly filters](../reference/manifest.md#reference-datasets)

## I have an Ensembl species and release

List files for the species and release. Use the `assembly` column to match the build used by your analysis and the `file` column to select the sequence you want.

```sh
mona search reference --provider ensembl --species homo_sapiens --release 116 --format fasta
mona add reference --name chr22 --provider ensembl --species homo_sapiens \
  --release 116 --format fasta --file '*.dna.chromosome.22.fa.gz' --out-dir refs/chr22
```

`--out-dir` preserves distribution-relative paths. Here the destination is `refs/chr22/fasta/homo_sapiens/dna/Homo_sapiens.GRCh38.dna.chromosome.22.fa.gz`. Use `--out` for one exact filename. Repeat `--file` for multiple members of a distribution.

## I have a GENCODE release and annotation set

Search the release for the human basic GTF. Compare the reported assembly (`GRCh38.p14` in this example) with your reference genome before registering the annotation.

```sh
mona search reference --provider gencode --species human --release 46 --format gtf
mona add reference --name genes --provider gencode --species human --release 46 \
  --format gtf --file 'gencode.v46.basic.annotation.gtf.gz'
```

With the default placement, the annotation installs at `data/genes/gencode.v46.basic.annotation.gtf.gz`. GENCODE publishes its MD5, which mona records during registration.

## Download your selection

For the Ensembl example, install the selected dataset and check its bytes. Substitute `genome` or `genes` if you used one of the other recipes.

```sh
mona install --pin --only chr22
mona install --check --only chr22
```

`--pin` records any missing digests on first acquisition and verifies any digests already in the lock. [Supported archives and formats](../reference/supported-data.md)
