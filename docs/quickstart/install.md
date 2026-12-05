# Install mona

mona v0.5.0 requires Python 3.11 or later and uses schema 4 for both project files. The [PyPI package](https://pypi.org/project/mona-biodata/) is named `mona-biodata`. The command is `mona`.

Use an existing Python environment, or create and activate one for mona.

```sh
python3 -m venv ~/.venvs/mona
. ~/.venvs/mona/bin/activate
```

## Install and verify { #verify-the-installation }

```sh
python -m pip install 'mona-biodata==0.5.0'
mona --version
```

The version command prints `mona 0.5.0`. If you used the virtual environment above, activate it again in a new terminal before running mona.

[Author an analysis](new-project.md) · [Reproduce a checkout](restore.md)
