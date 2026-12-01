# Install mona

Choose the method you use to manage command-line tools. You need Git to install mona from GitHub and aria2 to download data. The commands below are for Linux and macOS. If you received a `mona.toml` and `mona.lock` from a collaborator, follow the [shared project guide](../guides/shared-project.md) after installation.

=== "Pixi"

    If you need Pixi, follow the [Pixi installation instructions](https://pixi.prefix.dev/latest/installation/) and reopen your terminal. Create a workspace for the tools:

    ```sh
    pixi init mona-tools
    cd mona-tools
    pixi add 'python>=3.11' 'aria2>=1.35.0'
    pixi add --pypi 'mona-biodata @ git+https://github.com/K81ta/mona.git@main'
    pixi shell
    ```

    Run the guides inside this shell. In a new terminal, return to the tools workspace and run `pixi shell` again.

=== "uv"

    Install aria2 with your system package manager (for example, `brew install aria2` on macOS or `sudo apt install aria2` on Debian or Ubuntu). Then install mona:

    ```sh
    uv tool install --python 3.11 'git+https://github.com/K81ta/mona.git@main'
    ```

    If your shell cannot find `mona`, run `uv tool update-shell` and reopen your terminal.

=== "pip"

    Use Python 3.11 or later. Install aria2 with your system package manager (for example, `brew install aria2` on macOS or `sudo apt install aria2` on Debian or Ubuntu). Create and activate a virtual environment:

    ```sh
    python3 -m venv ~/.venvs/mona
    . ~/.venvs/mona/bin/activate
    python -m pip install 'git+https://github.com/K81ta/mona.git@main'
    ```

    Activate this environment again when you open a new terminal.

## Check your installation

```sh
aria2c --version
mona --help
```

Check that aria2 is version 1.35.0 or later and that mona lists its commands. The examples above install the current `main` branch. To install a particular tag, replace `@main` with that tag in the Git URL.
