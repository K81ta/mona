# Get a reference FASTA from Ensembl

Use the species, release and sequence type required by your analysis. This example selects human chromosome 22 from release 116. With [mona installed](../getting-started/install.md), you can search before creating a project.

```sh
mona search reference --provider ensembl --species homo_sapiens --release 116 \
  --format fasta --file '*.dna.chromosome.22.fa.gz'
```

Check the assembly and use the `relative_path` column for `add --file`. To explore another release or species, change those filters. Omit `--file` to list candidate FASTAs if you do not know the filename.

In your analysis directory, run `mona init` if you are starting a new project. Register the file under a local name, then install it:

```sh
mona add reference chr22 --provider ensembl --species homo_sapiens --release 116 \
  --format fasta --file '*.dna.chromosome.22.fa.gz'
mona install --only chr22
ls data/chr22/
```

With the default installation directory, the result is `data/chr22/Homo_sapiens.GRCh38.dna.chromosome.22.fa.gz`. To have mona unpack it, include `--extract` when adding the package.

If several files match, narrow the pattern to the file you want. To intentionally select multiple files from the same distribution, use `--files` with quoted patterns. [File selection rules](../manifest.md#reference-packages)
