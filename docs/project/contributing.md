# Contributing

Clone the [mona repository](https://github.com/K81ta/mona) and create a development environment with Python 3.11 or later. Install aria2 for download tests, then run:

```sh
git clone https://github.com/K81ta/mona.git
cd mona
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e . pytest
python -m pytest
```

## Preview documentation changes

Edit the Markdown in `docs/` and the navigation in `zensical.toml`. From the same environment, use the version of Zensical used by the Pages build:

```sh
python -m pip install zensical==0.1.4
bash scripts/build-changelog.sh
zensical build --clean --strict
zensical serve
```

Open the local address printed by the server. Check that the page is reachable from the relevant task or reference and that its examples match the CLI before opening a pull request. For suspected vulnerabilities, follow the [project security policy](https://github.com/K81ta/mona/blob/main/SECURITY.md).

## Release history

The Pages build generates the [Changelog](changelog.md) from published GitHub Releases, newest first. Previewing the history locally requires the GitHub CLI (authenticated) and jq. To correct a published entry, edit the release on GitHub. When a workflow publishes a release with its own `GITHUB_TOKEN`, dispatch `docs.yml` on `main` after publication to rebuild Pages.

To release a version, update `project.version` in `pyproject.toml` and the package version in `conda/recipe.yaml` together. After merging, tag the release commit with `v` followed by that version and push the tag. The tag workflow tests the installed wheel on Linux and macOS, checks both version numbers, publishes GitHub-generated release notes, and refreshes the Changelog.
