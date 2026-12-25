# Define and capture analysis inputs

Use Selections to name input groups and Bindings to record what each file represents. The same Logical Input can belong to multiple Selections. If an analysis uses identical bytes at two paths or in distinct roles, declare distinct Logical Inputs. mona can reuse the Content while keeping both occurrences in the Dataset ID. Each input belongs to at most one parent Binding.

## Specify groups and sample relationships

Suppose `mate1` and `mate2` are local one-file requests for `mate1.fastq` and `mate2.fastq`, and you have verified that they are a pair from one Run. Apply biological sample names only after reviewing the experimental records.

```sh
mona selection create pilot request:mate1 request:mate2
mona bind set read_pair Pair R1=request:mate1 R2=request:mate2
mona bind set run_a Run pair=read_pair
mona bind set sample_a Sample run=run_a --sample-key sample-a
mona sync --offline
mona list --selection pilot --output pilot-tables
```

This assumes the requests resolve locally or within the cache. `mona selection remove pilot request:mate2` removes membership from that Selection alone. It can produce a partial relationship in the scoped view. Use an explicit single-read workflow if that is intentional. Check `binding_edges.tsv` and completeness before using an exported table as a workflow input.

## Materialize a fixed analysis

```sh
mona snapshot create frozen.mona.json --selection pilot
mona register mate1.fastq mate2.fastq
mona materialize frozen.mona.json --target frozen-data --exact --offline
mona verify frozen.mona.json --target frozen-data --offline
```

Registration makes these separately provided bytes available to materialization without changing their original paths. Exact placement then checks relative paths and bytes. Use a new or empty target directory. An occupied exact target can be reused only if it has matching local placement evidence and all expected paths and bytes. Use separate directories for Snapshots that use the same relative names for different Content. When the data are already on hand, `capture` can save the Snapshot, verify exact placements, and export normalized input and relationship tables in one operation.

```sh
mona capture analysis.mona.json --selection pilot --offline
```

By default, `analysis.data/` contains the placed files and `analysis.listing/` contains the output bundle. If the workflow opens a custom location, use `--target DIRECTORY` and have it read the resulting paths relative to that directory. Keep the captured Snapshot with the workflow revision, software environment, and analysis parameters.
