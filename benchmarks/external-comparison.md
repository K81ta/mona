# External-tool comparison

The common endpoint is an explicit relative path list and the exact distribution bytes at those paths. Compare a portable recipe with enough retained metadata or a retained repository to reproduce that endpoint. Record which assets each tool needs for restoration. Use the same fixture manifest, origin, permissions, host, filesystem, process limits and worker count when the tools support equivalent settings. Keep environment installation, image pulls, fixture preparation and external verification outside the scored interval, and record their costs separately if measuring end-to-end onboarding. Use fresh directories and caches for cold trials. Keep the verified reusable assets specified by the task for warm trials. Alternate tool order and run the individual trials sequentially.

Use [the suite](README.md) for the reproducible runs on mona or v0.7.0. For external processes, capture monotonic wall time, process-tree CPU and peak RSS (document the process-tree method), and application I/O or syscall counters where available. Wrap a synthetic origin with the same counters as the suite, or keep a transfer log distinguishing metadata and body traffic. Record any payload bytes supplied by Git or the filesystem separately from HTTP traffic. Verify the same file list and digests after every run. Retain failures as failed attempts. Record actual tool, Git and backend versions as well as workflow-specific code and metadata sizes. Use null for an unavailable metric and document why.

## Shell acquisition

The bundled [fetch script](fetch.sh) uses a tab-separated manifest with URL, project-relative placement and SHA-256. It stages four files at a time, copies from a known prior project if present, verifies each file and then renames it to its intended placement. The script has no origin discovery or managed cache.

```sh
python benchmarks/run.py --work-root /tmp --output /tmp/mona-shell \
  --repetitions 3 --cases BM-01 BM-02 BM-03 --shell-only
```

In BM-02 and BM-03 the shell script receives the first project as a verified copy source. This tests the same zero-download or partial-reuse endpoint and charges for the resulting copy and integrity work. Record this explicit dependency when comparing ease of reuse. The manifest is benchmark input data and is retained with the acquired files so it can serve as a recipe. The reusable script is recorded separately from project-specific lines.

## nf-core/fetchngs

Use the public sequencing entry in [public-experiments.json](public-experiments.json). Preflight for experiment `SRX8171613` returned one run, `SRR11605097`. [ENA file report](https://www.ebi.ac.uk/ena/portal/api/filereport?accession=SRR11605097&result=read_run&fields=run_accession,experiment_accession,fastq_bytes,fastq_md5,fastq_ftp&format=tsv)

Before scoring, rerun the run and experiment queries from the experiment definition. Ensure the full experiment lists exactly the pinned run and byte count. Preflight the Nextflow version and a locally available supported container image/runtime without any public FASTQ in the work directory. Execute each tool from a separate fresh working directory. nf-core/fetchngs groups runs at the experiment level. This trial uses one run so the operations have the same file-set endpoint. [nf-core/fetchngs 2.0.0 usage](https://nf-co.re/fetchngs/2.0.0/docs/usage)

```sh
# In separate fresh directories. Use a real mona executable from the release.
printf '%s\n' SRR11605097 > ids.csv
nextflow run nf-core/fetchngs -r 2.0.0 -profile docker \
  --input ids.csv --outdir results --download_method ftp

mona init
mona add ena:SRR11605097 --placement reads
mona sync --max-download-bytes 16188804
```

Map the sole fetched FASTQ to `reads/SRR11605097.fastq.gz` using the generated run metadata and filename list, accounting for the placement step as part of the endpoint. Validate the archive MD5 and length independently and compare measured SHA-256 values of the compressed blobs. An alternative download backend or re-encoding step is a separate experiment and may require verification at the decompressed-record level. Report FTP and HTTPS as different transports if the tools use different routes. Include samplesheet/metadata generation as an output characteristic. [nf-core/fetchngs output](https://raw.githubusercontent.com/nf-core/fetchngs/2.0.0/docs/output.md)

## DVC

Compare adoption of existing files and recovery from a prepared local repository. Start with the BM-05 or BM-06 fixture files in `study/data/`, with separate empty directories for repository and store. Keep the store outside the study and outside all receiving worktrees. Record the bytes occupied by the local store separately. These are local filesystem experiments.

```sh
git init study
(
  cd study
  dvc init
  dvc config cache.type copy
  dvc add data
  git add --all
  git -c user.name=Benchmark -c user.email=benchmark@example.invalid commit -m 'Pin fixtures'
  dvc remote add -d local-store /absolute/benchmark-root/store
  dvc push
  git add .dvc/config
  git -c user.name=Benchmark -c user.email=benchmark@example.invalid commit -m 'Record local store'
)
git clone --no-local study dvc-restore
(cd dvc-restore && dvc pull)
```

For the adoption interval, score `dvc init` and `dvc add data`. Classify Git initialization and staging identical fixture files as setup. For the restoration interval, include the repository clone and pull from a store prepared before timing. Use the same restored file-set verification for the matching mona experiments. If measuring mona with a local source, precondition a read-only pool with the same bytes and include pool configuration when it forms part of the receiving workflow. [DVC add](https://doc.dvc.org/command-reference/add), [DVC pull](https://doc.dvc.org/command-reference/pull)

## DataLad and git-annex

Compare adoption of an existing file set and restoration from a prepared dataset that remains accessible to the receiver. Use independent fresh roots and capture the repository bytes on both ends. The commands below use an empty local configuration with Git author identity provided for benchmark commits. As file placement includes annex-managed links on some configurations, verify the bytes reached by each declared path and record link mode and file protection.

```sh
export GIT_AUTHOR_NAME=Benchmark GIT_COMMITTER_NAME=Benchmark
export GIT_AUTHOR_EMAIL=benchmark@example.invalid GIT_COMMITTER_EMAIL=benchmark@example.invalid
datalad create --force study
(cd study && datalad save -m 'Pin fixtures' data)
datalad clone /absolute/benchmark-root/study datalad-restore
(cd datalad-restore && datalad get data)
```

Score create and save for adoption. Score clone and get for restoration. Keep the data-bearing source repository available. If testing bare git-annex separately, use an initialized Git repository, `git annex init`, `git annex add data`, a Git commit, and then a clone followed by `git annex get data`. Announce the backend asset assumptions before comparing with another tool's publicly sourced definition. [DataLad create](https://handbook.datalad.org/en/latest/basics/101-101-create.html), [DataLad install and get](https://handbook.datalad.org/en/latest/basics/101-105-install.html)

## Workflow-managed input recipes

An optional workflow-manager condition uses a version-pinned Snakemake rule with the shell manifest and `fetch.sh`. Use one rule whose input is the TSV and whose outputs are the manifest's exact paths, plus the retained recipe. Set four available cores and call the shell fetcher with the same prior project where applicable. Run the rule twice for the unchanged-workspace scenario and in a clean work directory using the declared recipe for restoration. Compare needed operations and script/rule lines as well as byte identity. A recipe, a workflow engine's outputs and a pinned shareable definition serve different roles. List the components required for every restoration.
