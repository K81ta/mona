# Reproduce a checkout { #restore-a-checkout }

Start with the analysis repository URL and the commit or tag you received. [Install mona](install.md) and use the environment specified by the analysis.

## Clone the analysis repository { #get-example }

Replace the two placeholders with the repository URL and revision. Clone into a new directory and select that exact revision.

```sh
repo_url='REPOSITORY_URL'
revision='COMMIT_OR_TAG'
git clone "$repo_url" analysis
cd analysis
git switch --detach "$revision"
```

This revision should contain `mona.toml` and `mona.lock`. For each entry with `kind = "local"`, obtain the file from the author through the agreed channel and put it at its declared `out`, relative to the project directory. Git and mona do not fetch separately supplied files. [Read the local file handoff guide](../guides/local-and-urls.md#local-fastq)

## Install the inputs

```sh
mona install
```

mona reuses files that match the lock and downloads missing remote inputs. If an existing file differs, mona reports its path and leaves it in place. Move the file to an unused backup path and rerun `mona install` to retrieve the locked remote bytes. For a private file, put a matching copy at its declared path before retrying.

## Verify the checkout offline { #verify-offline }

```sh
mona check
```

Each `ok` row means the file's size and SHA-256 match the lock. When every selected path matches, the command exits successfully. To check a subset, repeat `--only OUT` for the desired paths. Run the analysis commands after the inputs pass. [Read the check statuses and exit codes](../reference/commands.md#verify-offline)
