# Get a gene annotation from GENCODE

For an analysis that needs the human GENCODE release 46 basic annotation, search for the GTF and its assembly. Search works outside a project.

```sh
mona search reference --provider gencode --species human --release 46 \
  --format gtf --file 'gencode.v46.basic.annotation.gtf.gz'
```

The matching row identifies assembly `GRCh38.p14`. Compare it with the reference sequence for the analysis. For another annotation set, omit `--file` to list the GTFs in this release, then use the desired `file` value in `add reference --file`.

In the directory with `mona.toml` (run `mona init` for a new project), register and install the annotation.

```sh
mona add reference --name genes --provider gencode --species human --release 46 \
  --format gtf --file 'gencode.v46.basic.annotation.gtf.gz'
mona install --only genes
mona install --check --only genes
```

GENCODE publishes an MD5 for this file, so the lock already has a digest after registration. With the default installation directory, the compressed annotation is at `data/genes/gencode.v46.basic.annotation.gtf.gz`. To keep a FASTA and this GTF in one project, use a distinct dataset name for each. [Supported sources and formats](../reference/supported-data.md)
