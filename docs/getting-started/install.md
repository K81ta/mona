# Install mona

mona requires Python 3.11 or later. Install Git to get mona from GitHub and aria2 1.35.0 or later to transfer remote data. These commands apply to Linux and macOS. Use a tab for the tool you already use, or use Pixi to install Python and aria2 together.

=== "Pixi"

    Follow the [Pixi installation instructions](https://pixi.sh/latest/installation/) and reopen your terminal. Create a workspace for the tools and activate it in the current shell.

    ```sh
    pixi init mona-tools
    cd mona-tools
    pixi add 'python>=3.11' 'aria2>=1.35.0'
    pixi add --pypi 'mona-biodata @ git+https://github.com/K81ta/mona.git@main'
    pixi shell
    ```

    Run the examples from this shell. In a new terminal, return to the tools workspace and run `pixi shell` again.

=== "uv"

    Install aria2 with your system package manager (for example, `brew install aria2` on macOS or `sudo apt install aria2` on Debian or Ubuntu). Then install mona.

    ```sh
    uv tool install --python 3.11 'git+https://github.com/K81ta/mona.git@main'
    ```

    If your shell cannot find `mona`, run `uv tool update-shell` and reopen your terminal.

=== "pip"

    Use Python 3.11 or later. Install aria2 with your system package manager (for example, `brew install aria2` on macOS or `sudo apt install aria2` on Debian or Ubuntu). Create and activate a virtual environment.

    ```sh
    python3 -m venv ~/.venvs/mona
    . ~/.venvs/mona/bin/activate
    python -m pip install 'git+https://github.com/K81ta/mona.git@main'
    ```

    Activate this environment again when you open a new terminal.

## Verify the installation

```sh
aria2c --version
mona --help
```

The first command prints the aria2 version. The second lists mona's commands. The examples install from `main`. To install a specific version, replace `@main` with a Git tag or commit that supports the documented file formats.

If you already have `mona.toml` and a matching, fully pinned `mona.lock`, [restore the recorded files](../guides/reproduce-a-dataset.md). To select data for a new project, [pin your first dataset](first-dataset.md).
