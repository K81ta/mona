# Lockfile and metadata cache

## Fields in mona.lock

| Field | Meaning |
| --- | --- |
| `lock_version` | Lockfile format version (currently integer `2`). |
| `directory` | Root directory for the installed data. |
| `packages` | Resolved packages, each with its name, category, provider (for public archives), declaration (`spec`) and selected files. |
| `packages.files` | Every file has a `path` and a `checksum` prefixed with `md5:` or `sha256:`. Remote files also record `url`, archive `filename`, and any known `size_bytes`. Local files record their project-relative path, SHA-256 and size. Remote paths are relative to the installation root. Read records identify the run. |

`mona lock` generates these records. After changing a manifest by hand, run `mona lock` to resolve it. [Lock updates](../commands.md#resolve-or-refresh-a-lock) · [Installation behavior](../commands.md#install-files)

## Metadata cache

Search and resolution store archive responses in `~/.cache/mona/` by default. Set `MONA_CACHE_DIR` to select another location. An offline metadata lookup requires a cached response for that query. Downloaded dataset files live under the project's installation root. Missing data files still require access to their download sources.

[Cache options and NCBI credentials](../commands.md#cache-and-credentials)
