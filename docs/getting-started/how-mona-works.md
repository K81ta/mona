# How mona works

`mona` separates *where an input comes from* from *which exact bytes were used*, anchoring both to the project-relative path your pipeline already opens.

## The two-file input contract

Every tracked input is identified by its project-relative `out` path across two Git-tracked files:

- **`mona.toml`** (`version = 5`) — declares each `out` path and its `source` recipe (`reads`, `reference`, `url`, or `local`).
- **`mona.lock`** (`"lock_version": 5`) — records each `out` path's normalized `source`, measured `size_bytes`, and measured `sha256`.

Because `out` is the shared identifier, you can change a file's `source`—for example, switching an unpublished FASTQ from `local` to a deposited ENA run—without altering the path your scripts read.

!!! note "Byte-level hashing includes compression wrappers"

    `mona lock` and `mona check` hash the exact bytes on disk that your analysis opens. For `.gz` files, this includes the gzip header and compression framing, not just the decompressed sequence contents. Recompressing a file changes its SHA-256 digest.

!!! note "No hidden cache or database"

    `mona.toml`, `mona.lock`, and the data files at their declared `out` paths hold all persistent state. There is no `.mona/` directory, shared global cache, or background daemon. `mona restore` reuses any file already at `out` whose size and SHA-256 match the lock, and `mona lock` and `mona check` never modify data files.

## Command separation

Commands are split into metadata, transfer, and local hashing operations so network access, file placement, and cryptographic verification stay explicit:

```text
Catalogs / URLs ── add ────────────────▶ mona.toml
mona.toml       ── fetch ──────────────▶ data files (missing remote)
mona.toml + data files ── lock ────────▶ mona.lock
mona.toml + mona.lock  ── status ──────▶ locked / unlocked / source-changed / removed
mona.toml + mona.lock  ── restore ─────▶ data files (verified against lock)
mona.lock + data files ── check ───────▶ ok / missing / mismatch / unreadable
```

| Group | Commands | Network | Reads data files | Purpose |
| --- | --- | --- | --- | --- |
| **Metadata** | `init`, `add`, `status` | `add` only | No | Initialize `mona.toml`, resolve catalog entries without downloading data, and compare `mona.toml` against `mona.lock`. (`search` queries catalogs without touching project files.) |
| **Transfer** | `fetch`, `restore` | When missing | `restore` verifies | `fetch` obtains missing files from `mona.toml` without reading `mona.lock`. `restore` requires matching manifest and lock entries across the requested scope and verifies every file against `mona.lock`. |
| **Local hashing** | `lock`, `check` | No | Yes (except `lock --prune`) | `lock` measures files at `out` and writes `mona.lock` (`--prune` drops undeclared records). `check` verifies files on disk against `mona.lock` alone. |

## Manifest and lock states

When you run `mona status` or `mona restore`, `mona` compares each `out` path in `mona.toml` against `mona.lock` before transferring any data:

| Manifest vs. lock | `mona status` | `mona restore` behavior in scope |
| --- | --- | --- |
| Same `out` and same `source` | `locked` | Reuses a matching file or downloads the missing file and verifies its size and SHA-256. |
| Declared `out` has no lock record | `unlocked` | Fails with exit `1` (`no locked digest`). |
| Same `out` with different `source` | `source-changed` | Reports the changed source fields and fails with exit `1`. |
| Locked `out` removed from `mona.toml` | `removed` | Full `restore` fails with exit `1`. Selective `restore OUT ...` rejects the undeclared path with exit `2`. |

Run `mona status --check` in CI or pre-commit hooks to fail with exit `1` whenever `mona.lock` is missing or any path is not `locked`.

## Where mona fits in your stack

| Tool | Role in a project | What it tracks or stores |
| --- | --- | --- |
| **Git** | Source code and revision history | Analysis scripts, workflows, `mona.toml`, and `mona.lock` |
| **Pixi / Conda** | Software environment management | Compilers, bioinformatics tools, and Python packages |
| **Snakemake / Nextflow** | Workflow execution | Task graph and execution rules reading `out` paths |
| **Git LFS** | Large binary Git storage | Binary objects uploaded to a Git LFS server |
| **DVC** | Data versioning with remote storage | Artifacts pushed to user-managed object storage (S3, GCS, SSH) |
| **mona** | Declarative input lockfile | Public archive recipes, `local` declarations, and SHA-256 digests at project-relative paths |
