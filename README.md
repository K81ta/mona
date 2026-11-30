# mona

`mona` is a command-line package manager for public biological datasets. Describe the reference files and sequencing reads your analysis needs in `mona.toml`. Commit that manifest and the generated `mona.lock` alongside your analysis so collaborators can install the same files.

## Installation

Install Git and the latest stable Python 3 release. The examples use Python 3.15, and mona supports Python 3.11 or later. [Python downloads](https://www.python.org/downloads/)

Downloads require `aria2c` from aria2 1.35.0 or later. On a cluster without sudo access, use `conda install -c conda-forge 'aria2>=1.35.0'` in your active environment or `pixi global install 'aria2>=1.35.0'`. On macOS you can use `brew install aria2`, and on Debian or Ubuntu you can use `sudo apt install aria2`. Check your installation with `aria2c --version`.

To install the latest development code and dependency updates from `main`, use a virtual environment.

```sh
python3.15 -m venv ~/.venvs/mona
. ~/.venvs/mona/bin/activate
python -m pip install --upgrade pip
python -m pip install 'git+https://github.com/K81ta/mona.git@main'
```

Alternatively, use `uv tool install --python 3.15 'git+https://github.com/K81ta/mona.git@main'` to install the command in its own environment. For the published release, replace `@main` with `@v0.1.0` in either command.

For an editable installation from source, start in the directory where you keep your checkouts.

```sh
git clone https://github.com/K81ta/mona.git
cd mona
python3.15 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e .
```

## Quickstart

Try a complete installation with the human mitochondrial chromosome from Ensembl release 116. The compressed FASTA is only 5,400 bytes, so you can download it and inspect the result in a new project.

```sh
mkdir mona-example
cd mona-example
mona init

mt=Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz
mona search reference --provider ensembl --release 116 --species homo_sapiens --format fasta --file "$mt"
mona add reference human_mt --provider ensembl --release 116 --species homo_sapiens --format fasta --file "$mt" --extract
mona install --locked
head -n 1 data/human_mt/Homo_sapiens.GRCh38.dna.chromosome.MT.fa
```

The FASTA header starts with `>MT`. Search prints matching files and their URLs as a tab-separated table. `add` records the declaration below in `mona.toml` and locks the selected file in `mona.lock`. The package name sets the output directory, and `--extract` removes the `.gz` or `.bgz` suffix when mona installs the verified file.

```toml
version = 1
directory = "data"

[reference.human_mt]
provider = "ensembl"
release = "116"
species = "homo_sapiens"
format = "fasta"
file = "Homo_sapiens.GRCh38.dna.chromosome.MT.fa.gz"
extract = true
```

You can also edit the manifest directly and run `mona lock`. A reference declaration selects one distribution from NCBI RefSeq, NCBI GenBank, Ensembl, or GENCODE. Use `--file` when a pattern matches exactly one file. With `--files`, each pattern must match at least one file, and mona selects the union of the matches. Omitting both options works when the other filters identify exactly one file. Patterns match case-sensitive paths relative to the distribution directory. Quote them to prevent shell expansion.

To include a human gene annotation from GENCODE, append this declaration to the manifest and run `mona lock`.

```toml
[reference.human_gtf]
provider = "gencode"
species = "human"
release = "47"
file = "gencode.v47.basic.annotation.gtf.gz"
```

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
