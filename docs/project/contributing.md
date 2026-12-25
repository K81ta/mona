# Contribute to mona

With Python 3.11 or later, clone the repository and install the checkout in a development environment:

```sh
git clone https://github.com/K81ta/mona.git
cd mona
python -m pip install -e . pytest ruff zensical==0.1.4
ruff check src tests
python -m pytest
```

Tests use isolated configuration and storage, loopback origins, and recorded archive responses. The standard tests run without internet access. When you need a live smoke test, use a small public input, set a payload budget before acquisition, and record both the result and bytes received.

## Preview the documentation

Edit English pages under `docs/` and navigation in `zensical.toml`. Use the installed CLI and automatic documentation example tests for command changes. Update the versioned release notes in `docs/project/`, then regenerate the changelog index and build locally.

```sh
bash scripts/build-changelog.sh
zensical build --strict
zensical serve
```

Include a public accession or minimal redacted example when reporting a data-specific bug. Remove credentials, private sample identifiers, and unpublished paths before sharing diagnostics. Use [private vulnerability reporting](https://github.com/K81ta/mona/security/advisories/new) for security issues and [GitHub issues](https://github.com/K81ta/mona/issues/new/choose) for other reports.
