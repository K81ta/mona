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
zensical build --clean --strict
zensical serve
```

Open the local address printed by the server. Check that the page is reachable from the relevant task or reference and that its examples match the CLI before opening a pull request. For suspected vulnerabilities, follow the [project security policy](https://github.com/K81ta/mona/blob/main/SECURITY.md).
