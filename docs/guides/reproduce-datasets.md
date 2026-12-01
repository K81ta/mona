# Reproduce a dataset

To restore the inputs for an analysis on another machine or in CI, check out the revision containing both `mona.toml` and `mona.lock`. For any local inputs, place the files at the project-relative paths declared in the manifest.

With [mona installed](../getting-started/install.md), run this command in the directory containing both project files:

```sh
mona install
```

mona checks that the manifest matches the lockfile, verifies existing files, and downloads missing remote files from their recorded sources. If the manifest and lockfile disagree, restore both from the intended revision and retry.

The remote files are available under the configured installation directory (`data/` by default). Use the paths recorded in `mona.lock` to locate the inputs for the analysis.
