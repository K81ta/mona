# How mona works

`mona` separates *where an input comes from* from *which exact bytes were used*, anchoring both to the project-relative path your pipeline already opens.

## The two-file input contract

Every tracked input is identified by its project-relative `out` path across two plain-text project files:

- **`mona.toml`** (`version = 6`) — declares each `out` path and its `source` recipe (`reads`, `reference`, `zenodo`, `url`, or `local`).
- **`mona.lock`** (`"lock_version": 6`) — records each `out` path's measured `size_bytes` and `sha256`.

Because `out` is the shared identifier, you can change a file's `source`—for example, switching an unpublished FASTQ from `local` to a deposited ENA run—while keeping the path and the original lock record.

!!! note "Byte-level hashing includes compression wrappers"

    `mona lock` and `mona check` hash the exact bytes your analysis opens. For `.gz` files, this includes the gzip header and compression framing. Recompressing a file changes its SHA-256 digest.

!!! note "No hidden cache or database"

    `mona.toml`, `mona.lock`, and the data files at their declared `out` paths hold all persistent state. There is no `.mona/` directory, shared global cache, or background daemon. `mona restore` reuses any file already at `out` whose size and SHA-256 match the lock. `mona lock` reads existing files and downloads missing remote files only with `--fetch`.

## Command flow

Commands use the manifest, lock, and data files as follows:

```mermaid
flowchart LR
    C["Catalogs / URLs"]
    M["mona.toml"]
    D["Files at out"]
    L["mona.lock"]

    C -->|search / add| M
    M -->|fetch / lock --fetch / restore| D
    D -->|lock| L
    M <-->|status| L
    L -->|restore / check| D
```

- **Acquisition and restoration** — `fetch` downloads missing remote files from `mona.toml` without consulting `mona.lock`. `lock --fetch` downloads missing remote files and hashes each during transfer. `restore` uses the declared sources and verifies each file against its lock record.
- **Path and byte verification** — `status` compares paths in `mona.toml` and `mona.lock` without reading data files. `check` verifies data files on disk against `mona.lock` offline (even without `mona.toml`).

See the [CLI reference](../reference/cli.md) for all commands, flags, and exit codes.

## Manifest and lock states

When you run `mona status` or `mona restore`, `mona` compares each `out` path in `mona.toml` against `mona.lock` before transferring any data:

| Manifest vs. lock | `mona status` | `mona restore` behavior in scope |
| --- | --- | --- |
| Same `out` in both files | `locked` | Reuses a matching file or downloads the missing file and verifies its size and SHA-256. |
| Declared `out` has no lock record | `unlocked` | Fails before transfer (`no locked digest`). |
| Locked `out` removed from `mona.toml` | `removed` | Full `restore` fails before transfer; selective `restore OUT ...` rejects the undeclared path. |
