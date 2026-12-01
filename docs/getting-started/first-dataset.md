# Your first dataset

Download the human mitochondrial chromosome from Ensembl release 116 and inspect its FASTA header. Start in a terminal where [mona and aria2 are installed](install.md).

## Create a project

```sh
mkdir mona-example
cd mona-example
mona init
```

You now have a `mona.toml` in this directory. Run the rest of the example here.

## Select the sequence

```sh
mona add reference mt \
  --provider ensembl --species homo_sapiens --release 116 \
  --format fasta --file '*.dna.chromosome.MT.fa.gz'
```

`mt` is the local name for this dataset. Open `mona.toml` to see your declaration. The next command, `mona lock`, downloads this Ensembl archive to calculate its SHA-256.

## Download and check the FASTA

```sh
mona lock
mona install
gzip -dc data/mt/Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz | head -n 1
```

Look for a FASTA header beginning with `>MT`. Tools that require uncompressed FASTA can decompress it downstream.

## Share the result

Send `mona.toml` and `mona.lock` to a colleague. With mona installed, they can put both files in a new directory and run `mona install` there to fetch the same sequence. [Instructions for the recipient](../guides/shared-project.md) · [How mona reproduces a dataset](reproducibility.md)
