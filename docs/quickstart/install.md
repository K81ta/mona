# Install mona

Install [mona-biodata from PyPI](https://pypi.org/project/mona-biodata/) to get the `mona` command on Linux or macOS. Use Python 3.11 or later. Install aria2 1.35.0 or later to download remote files.

=== "Pixi"

    [Install Pixi](https://pixi.sh/latest/installation/) and reopen your terminal. Create a workspace for your tools.

    ```sh
    pixi init mona-tools
    cd mona-tools
    pixi add 'python>=3.11' 'aria2>=1.35.0'
    pixi add --pypi mona-biodata
    pixi shell
    ```

    Run mona from this shell. In a new terminal, run `pixi shell` from the tools workspace again.

=== "uv"

    Install aria2 with `brew install aria2` on macOS or `sudo apt install aria2` on Debian or Ubuntu. Install mona into a uv tool environment.

    ```sh
    uv tool install mona-biodata
    ```

    If the command is outside your shell's search path, run `uv tool update-shell` and reopen your terminal.

=== "pip"

    Install aria2 with `brew install aria2` on macOS or `sudo apt install aria2` on Debian or Ubuntu. Use Python 3.11 or later to create a virtual environment.

    ```sh
    python3 -m venv ~/.venvs/mona
    . ~/.venvs/mona/bin/activate
    python -m pip install mona-biodata
    ```

    Activate the environment again when you open a new terminal.

## Verify the installation

```sh
aria2c --version
mona --version
mona --help
```

Read the aria2 version on the first line. Run `mona --version` to print the installed version. The mona help lists `init`, `search`, `add`, `lock`, and `install`.

[Pin inputs for a new analysis](new-project.md) · [Restore a checkout with a pinned lock](restore.md)
