# How mona works

`mona` separates *where an input comes from* from *which exact bytes were used*, anchoring both to the project-relative path your pipeline already opens.

## The two-file input contract

Every tracked input is identified by its project-relative `out` path across two plain-text project files:

- **`mona.toml`** (`version = 5`) — declares each `out` path and its `source` recipe (`reads`, `reference`, `url`, or `local`).
- **`mona.lock`** (`"lock_version": 5`) — records each `out` path's normalized `source`, measured `size_bytes`, and measured `sha256`.

Because `out` is the shared identifier, you can change a file's `source`—for example, switching an unpublished FASTQ from `local` to a deposited ENA run—without altering the path your scripts read.

!!! note "Byte-level hashing includes compression wrappers"

    `mona lock` and `mona check` hash the exact bytes on disk that your analysis opens. For `.gz` files, this includes the gzip header and compression framing, not just the decompressed sequence contents. Recompressing a file changes its SHA-256 digest.

!!! note "No hidden cache or database"

    `mona.toml`, `mona.lock`, and the data files at their declared `out` paths hold all persistent state. There is no `.mona/` directory, shared global cache, or background daemon. `mona restore` reuses any file already at `out` whose size and SHA-256 match the lock, and `mona lock` and `mona check` never modify data files.

## Command flow

Commands keep catalog resolution, network transfers, and local cryptographic verification separate:

```mermaid
flowchart LR
    C["Catalogs / URLs"]
    M["mona.toml"]
    D["Files at out"]
    L["mona.lock"]

    C -->|search / add| M
    M -->|fetch| D
    D -->|lock| L
    M <-->|status| L
    L -->|restore / check| D
```

- **`fetch` vs. `restore`**: `fetch` downloads missing remote files from `mona.toml` without consulting `mona.lock`. `restore` requires matching declarations and lock records across the requested scope and verifies every file against `mona.lock`.
- **`status` vs. `check`**: `status` compares `mona.toml` against `mona.lock` without reading data files. `check` verifies data files on disk against `mona.lock` offline (even without `mona.toml`).

See the [CLI reference](../reference/cli.md) for all commands, flags, and exit codes.

## Manifest and lock states

When you run `mona status` or `mona restore`, `mona` compares each `out` path in `mona.toml` against `mona.lock` before transferring any data:

| Manifest vs. lock | `mona status` | `mona restore` behavior in scope |
| --- | --- | --- |
| Same `out` and same `source` | `locked` | Reuses a matching file or downloads the missing file and verifies its size and SHA-256. |
| Declared `out` has no lock record | `unlocked` | Fails before transfer (`no locked digest`). |
| Same `out` with different `source` | `source-changed` | Reports changed source fields and fails before transfer. |
| Locked `out` removed from `mona.toml` | `removed` | Full `restore` fails before transfer; selective `restore OUT ...` rejects the undeclared path. |
