# Contribute to mona

Clone the repository with Python 3.11 or later and Git installed. Install aria2 for download tests and run the test suite from a virtual environment.

```sh
git clone https://github.com/K81ta/mona.git
cd mona
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e . pytest
python -m pytest
```

## Preview the documentation

Edit the English Markdown under `docs/` and the navigation in `zensical.toml`. Generate the release page with GitHub CLI and jq, then build using the same Zensical version as GitHub Pages.

```sh
python -m pip install zensical==0.1.4
bash scripts/build-changelog.sh
zensical build --clean --strict
zensical serve
```

Follow a task link from Home to a recipe. Compare the rendered command, its output columns, and the destination with the documented release. Check the two comparison panels and scrollable TSV at a narrow viewport.

## Publish release notes

The build generates the [Changelog](changelog.md) from the published `v0.4.0` GitHub Release. To correct the upstream notes, edit that release. For a later documentation release, update the documented version and the generator's tag together.

To release the package, update the version in `pyproject.toml` and `conda/recipe.yaml` together and tag the merged commit with `v` followed by that version. The release workflow tests the wheel, publishes the release notes, and dispatches the Pages build.

[Report an issue](https://github.com/K81ta/mona/issues/new/choose) · [Report a suspected vulnerability privately](https://github.com/K81ta/mona/blob/main/SECURITY.md)
