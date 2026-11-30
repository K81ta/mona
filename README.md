# mona

`mona` is a command-line package manager for public biological datasets. Describe the reference files and sequencing reads your analysis needs in `mona.toml`. Commit that manifest and the generated `mona.lock` alongside your analysis so collaborators can install the same files.

## Installation

Use Python 3.11 or later and Git. Downloads require the `aria2c` executable from the aria2 package. On a cluster without sudo access, use `conda install -c conda-forge aria2` in your active environment or `pixi global install aria2`. On macOS you can use `brew install aria2`, and on Debian or Ubuntu you can use `sudo apt install aria2`. Check your installation with `aria2c --version`.

The following commands install mona directly from GitHub in a virtual environment.

```sh
python3 -m venv ~/.venvs/mona
. ~/.venvs/mona/bin/activate
python -m pip install 'git+https://github.com/K81ta/mona.git@v0.1.0'
```

Alternatively, use `uv tool install 'git+https://github.com/K81ta/mona.git@v0.1.0'` to install the command in its own environment. Omit `@v0.1.0` to install the default branch.

For an editable installation from source, start in the directory where you keep your checkouts.

```sh
git clone https://github.com/K81ta/mona.git
cd mona
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e .
```

## Install a cattle assembly report

From a directory where you keep analysis projects, run the following commands to download one small text report for the *Bos taurus* ARS-UCD2.0 assembly.

```sh
mkdir mona-example
cd mona-example
mona init

report=GCF_002263795.3_ARS-UCD2.0_assembly_report.txt
mona search reference --provider ncbi_refseq --assembly GCF_002263795.3 --file "$report"
mona add reference cow_report --provider ncbi_refseq --assembly GCF_002263795.3 --file "$report"
mona install --locked
head -n 6 "data/cow_report/$report"
```

Search prints a tab-separated table of matching files and their URLs. `add` writes the declaration below to `mona.toml` and records the selected file in `mona.lock`. The name `cow_report` determines the subdirectory under `data/`.

```toml
version = 1
directory = "data"

[reference.cow_report]
provider = "ncbi_refseq"
assembly = "GCF_002263795.3"
file = "GCF_002263795.3_ARS-UCD2.0_assembly_report.txt"
```

You can also edit the manifest directly and run `mona lock`. A reference declaration selects one distribution from NCBI RefSeq, NCBI GenBank, Ensembl, or GENCODE. Use `--file` when a pattern matches exactly one file. With `--files`, each pattern must match at least one file, and mona selects the union of the matches. Omitting both options works when the other filters identify exactly one file. Patterns match case-sensitive paths relative to the distribution directory. Quote them to prevent shell expansion.

For example, append these two declarations to the manifest above and run `mona lock` to resolve a mitochondrial sequence from Ensembl and a human gene annotation from GENCODE.

```toml
[reference.human_mt]
provider = "ensembl"
species = "homo_sapiens"
release = "116"
format = "fasta"
file = "Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz"
extract = true

[reference.human_gtf]
provider = "gencode"
species = "human"
release = "47"
file = "gencode.v47.basic.annotation.gtf.gz"
```

`extract = true` (CLI flag `--extract`) removes the `.gz` or `.bgz` suffix when installing the verified file. For example, `mona install --locked --only human_mt` writes `data/human_mt/Homo_sapiens.GRCh38.dna.chromosome.MT.fa`.

## Discover and lock sequencing reads

Run these commands in the data project to see which runs are available for a GEO sample, then record the run list and files. Search reports the file count and total bytes per run so you can check the download size before installing.

```sh
mona search reads GSM3895942 --format ena_fastq
mona add reads rna GSM3895942 --format ena_fastq
```

Supported read formats are `ena_fastq`, `submitted`, and `sra`. An unchanged declaration keeps its locked run list. To check for newly available runs, use `mona lock --refresh rna` and review the lockfile diff. To download the locked reads, run `mona install --locked --only rna`. Each run gets its own directory under `data/rna/`.

## Reproduce an installation

| Command | When to use it |
| --- | --- |
| `mona lock` | Resolve new or changed declarations after editing the manifest. |
| `mona install` | Bring the lock up to date and install the files. |
| `mona install --locked` | Require the manifest and lock to agree before installing. |
| `mona install --frozen` | Install using the lock alone, including its recorded destination directory. |

`mona init --directory datasets` selects a different data directory for a new project. At install time, `--only` takes comma-separated package names and `--jobs` sets the maximum number of simultaneous downloads (default 4).

On a first install, mona can reuse an existing, untracked file when the declaration keeps the original bytes and the file matches the locked checksum. If verification fails, the lock has only a size, or the destination is for extracted content, mona stops and preserves the existing file. Move it aside before retrying.

Search and lock can use cached metadata with `--offline`. The default cache is `~/.cache/mona`. Set `MONA_CACHE_DIR` to change it. Use `mona search` with `--refresh` to update cached search results. Installation downloads missing data files separately.

Set `NCBI_API_KEY` to use your key for HTTPS requests to NCBI Datasets and Entrez E-utilities.

## License

The mona software is distributed under the [MIT License](LICENSE).
