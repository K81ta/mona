# Installation

`mona` requires Python 3.11 or later. The package is published on PyPI as `mona-biodata` and provides the `mona` command.

=== "Pixi"

    ```sh
    pixi add --pypi mona-biodata
    ```

=== "uv"

    ```sh
    uv tool install mona-biodata
    ```

=== "pip"

    ```sh
    pip install mona-biodata
    ```

=== "From GitHub"

    ```sh
    uv tool install git+https://github.com/K81ta/mona.git
    ```

??? tip "Installing in a dedicated virtual environment"

    ```sh
    python3 -m venv .venv
    . .venv/bin/activate
    python -m pip install mona-biodata
    ```

Verify the installation:

```sh
mona --version
```
