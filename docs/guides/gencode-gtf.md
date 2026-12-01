# Get a gene annotation from GENCODE

For an analysis that needs human GENCODE release 46 basic annotation, first check the GTF and its assembly. Search works outside a mona project.

```sh
mona search reference --provider gencode --species human --release 46 \
  --format gtf --file 'gencode.v46.basic.annotation.gtf.gz'
```

The matching row identifies assembly `GRCh38.p14`. Check that it is appropriate for your reference sequence. If you need another annotation set, omit `--file` to inspect the GTFs in this release, then copy the desired `relative_path` into `add reference --file`.

In the directory with your `mona.toml` (run `mona init` for a new project), add and install the annotation:

```sh
mona add reference genes --provider gencode --species human --release 46 \
  --format gtf --file 'gencode.v46.basic.annotation.gtf.gz'
mona lock
mona install --only genes
ls data/genes/
```

With the default installation directory, the compressed annotation is at `data/genes/gencode.v46.basic.annotation.gtf.gz`. You can keep a FASTA and this GTF in one project by giving each package a distinct name. [Supported sources and formats](../reference/supported-data.md)
