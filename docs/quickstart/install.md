# Install mona

These instructions build the unreleased mona v0.5.0 from the source checkout that contains this guide. This version uses format 4 for the manifest and lock. Use Python 3.11 or later. If you install a published [mona-biodata release from PyPI](https://pypi.org/project/mona-biodata/), use the documentation for that release.

Clone the repository and switch to the revision containing this guide if you are reading it from a branch or commit other than the default branch.

```sh
git clone https://github.com/K81ta/mona.git
cd mona
```

=== "Pixi"

    [Install Pixi](https://pixi.sh/latest/installation/) and reopen your terminal. In the checkout, create a workspace for the tools.

    ```sh
    pixi init
    pixi add 'python>=3.11' pip
    pixi shell
    python -m pip install .
    ```

    In a new terminal, open the Pixi shell from the checkout before switching to your analysis directory.

=== "uv"

    Install the command-line tool from the checkout.

    ```sh
    uv tool install .
    ```

    If the command is outside your shell's search path, run `uv tool update-shell` and reopen your terminal.

=== "pip"

    Create and activate a virtual environment, then install the package from the checkout.

    ```sh
    python3 -m venv ~/.venvs/mona
    . ~/.venvs/mona/bin/activate
    python -m pip install .
    ```

    Activate the environment again when you open a new terminal.

## Verify the installation

```sh
mona --version
mona --help
```

The help for this checkout lists `init`, `search`, `add`, `lock`, `install`, and `check`. mona downloads HTTP and HTTPS files with httpx and FTP files with the Python standard library. No separate downloader executable is required.

[Lock inputs for a new analysis](new-project.md) · [Restore a checkout](restore.md)
