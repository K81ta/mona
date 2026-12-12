# Use mona with Pixi and workflow engines

## Pin mona in a Pixi environment

From an existing Pixi workspace, when the release is available:

```sh
pixi add --pypi 'mona-biodata==0.8.0'
pixi run mona --version
pixi run mona status
```

During development, `pixi run python -m pip install /path/to/mona` in a disposable Python environment can exercise a source checkout. The environment configuration identifies the software. The project Snapshot identifies the data.

## Supply files to Snakemake, Nextflow, or scripts

Run acquisition on the node that has network access. Have the workflow consume an explicit Snapshot and normalized listing. Run verification with `--offline` in disconnected jobs.

```sh
mona materialize analysis.mona.json --target analysis-data --exact --offline
mona verify analysis.mona.json --target analysis-data --offline
mona list analysis.mona.json --table inputs --format tsv > analysis-inputs.tsv
```

In Snakemake, read the TSV with a tab-delimited parser and use the placement paths under `analysis-data/` for rule inputs. In Nextflow, use `splitCsv(header: true, sep: '\t')`, then construct channels using the same root and the relationships you validated from `binding_edges.tsv`. Use unique Logical Input IDs as join keys. Preserve the Snapshot, environment revision, workflow parameters, and working-directory convention with the run.

Keep network requests out of per-sample jobs. Share a trusted pool, or use the login node to prepare the data and then pass the verified target directory to jobs. Use [capture](analysis-inputs.md) to preserve the exact analysis definition and tables together.
