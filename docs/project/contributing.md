# Contribute to mona

Clone the repository with Python 3.11 or later and Git installed. Run the test suite from a virtual environment.

```sh
git clone https://github.com/K81ta/mona.git
cd mona
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e . pytest
python -m pytest
```

## Preview the documentation

Edit the English Markdown under `docs/` and the navigation in `zensical.toml`. Generate the changelog with GitHub CLI and jq, then build using the same Zensical version as GitHub Pages.

```sh
python -m pip install zensical==0.1.4
bash scripts/build-changelog.sh
zensical build --clean --strict
zensical serve
```

Follow a task link from Home to a recipe. Compare the rendered command, its output columns, and the destination with the checkout you are documenting. Check the two comparison panels and scrollable TSV at a narrow viewport.

## Publish a release

The [Changelog](changelog.md) lists pull requests merged into `main`, newest first. Pages takes each title and link directly from GitHub and rebuilds after each merge.

To release the package, update the version in `pyproject.toml`, `conda/recipe.yaml`, and `CITATION.cff` together. Set `date-released` in `CITATION.cff` when the publication date is known. Tag the merged commit with `v` followed by that version. The release workflow tests the wheel and publishes the release notes.

After the tag's tests pass and the GitHub release is available, open **Actions → Publish to PyPI → Run workflow**. Select the `main` branch, enter that release tag (including the leading `v`) in **Release tag**, and start the workflow. It builds from the tag and checks the name and version in both distributions before uploading to PyPI.

To test the published release, run `uvx --refresh --from 'mona-biodata==VERSION' mona --version`, replacing `VERSION` with the tag's version without the leading `v`. Compare the output with the release tag.

Set `project.extra.docs_version` in `zensical.toml` to the version the documentation covers. The header links to the published release list. Once the release is available, update the installation instructions and the example on [Cite mona](citation.md).

[Report an issue](https://github.com/K81ta/mona/issues/new/choose) · [Report a suspected vulnerability privately](https://github.com/K81ta/mona/blob/main/SECURITY.md)
