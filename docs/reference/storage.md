# Storage configuration, security, and recovery

## Configuration

mona works with a per-user cache and defaults that require no setup. An absolute XDG directory overrides its corresponding fallback. Relative XDG values fall back to the defaults.

| Setting | Location and purpose |
| --- | --- |
| `XDG_CACHE_HOME` | `$XDG_CACHE_HOME/mona/` or `~/.cache/mona/`. Contains the private content store, indexes, and the external file registration database `external.sqlite3`. |
| `XDG_CONFIG_HOME` | `$XDG_CONFIG_HOME/mona/pools.json` or `~/.config/mona/pools.json`. Local pool registry. |
| `XDG_STATE_HOME` | `$XDG_STATE_HOME/mona/approvals/` or `~/.local/state/mona/approvals/`. Saved strict execution approvals. |
| `TMPDIR` | Affects the system temporary root used for private transfer staging. Its stage directories require caller ownership and private permissions. |
| `mona.toml` and `.mona/` | Intent governs what to use and where. Workspace bookkeeping and journals live in the project. |

The pool configuration is a JSON object with a `pools` list. Each entry has a `name`, absolute `directory` and `index` paths, and boolean `trusted`. Use `mona pool add` and `mona pool remove` to edit it. The CLI defaults the index to `DIRECTORY/.mona-pool.json`. Pool readers use the indexed generation. Pool administrators rebuild or update the index and control its underlying files.

Public metadata and independent public verification do not inherit proxy credentials or authentication from the environment. Use supported anonymous endpoints. TLS uses certificate validation. The separate anonymous verification path excludes pre-existing local data, registrations, caches, and pools.

## Cache and pool trust

mona treats the cache as reuse of known bytes. Archive selection and byte identity come from Intent, Snapshots, and current evidence. For unpinned inputs, reuse needs evidence such as current strong checksums, or a confirmed immutable archive distribution with matching prior acquisition evidence. Current provider evidence can invalidate a previously acquired distribution before it is pinned. For example, a changed Ensembl BSD checksum or block count prevents reuse under the old evidence. A fixed pin continues to name its original SHA-256 and size. An unpinned mutable URL can serve different bytes even if a similarly named file is already in the cache. Registration measures a file and records where it lives. Changed registrations must be verified against the pin before use. Registration indexes are per user and may support reuse across that user’s projects. Filesystem permissions govern access to the files. Use separate accounts or separate index and storage locations when projects require isolation.

An object's content identity is a digest and its size. Cache metadata speeds lookup and can be rebuilt. Full verification hashes the object. If bytes fail verification, plan an acquisition of the exact Content from a separate measured source. A configured pool is read-only during normal use. Administrator commands explicitly update its inventory. Do not treat permissions as access control by themselves if other privileged users or services can mutate the pool.

## Placement methods

- **Existing** keeps a suitable file already at the expected destination after verification.
- **Reflink** makes a copy-on-write file when supported on the source and destination filesystem.
- **Copy** creates an independent file and uses space for the full payload.
- **Symlink** points to a verified immutable entry in a trusted read-only shared pool. The mount and permissions must remain stable. Workspace tools must treat linked inputs as read-only.
- **Registered** references existing measured bytes elsewhere in normal mode when requested. Exact placement requires files at the declared paths within the target.
- **Hardlink** is rejected for workspace materialization because writes can affect the shared inode.

Normal selection considers reflinks, approved symlinks, and copies where safe. `--exact` verifies the required layout and bytes. A new exact placement uses an empty or absent target. Reusing a populated target requires matching local evidence tied to the directory and the expected paths, digests, and sizes. mona records this evidence in a directory extended attribute where supported. If it is absent or the directory has stray or changed files, use a fresh target. `--no-copy` can make an operation fail on filesystems without the required optimization. Keep cache and pools on appropriate filesystems for your workload, and provide a separate fresh target if different bytes use the same relative path.

## Transfer and space limits

`plan` may make metadata requests. It reads evidence without acquiring file bodies. It distinguishes logical bytes, unique Content, proven and conditional reuse, downloads, unavailable estimates, and temporary and additional storage. Free space and filesystem features can change between plan and execution.

The `--max-download-bytes` cap counts application payload bytes read across parallel transfers and retries in the current invocation. Previously staged bytes can be reused, while application bytes received again on retry consume the new limit. Archive metadata, TLS, HTTP/FTP framing, and any bytes buffered by the operating system outside the application are outside that counter. Use a separate system or network limit if the policy covers all on-wire traffic. Set `--offline` to avoid external requests entirely. Explicitly allow unknown sizes only when you can accommodate streamed validation and a transfer stopping at its limit. An overlong body can deliver one additional diagnostic byte for the attempted stream. mona charges it to the operation and rejects the transfer.

A validated HTTP partial can resume with the same effective URL, strong ETag, a matching Content-Range, and measured saved bytes. Changed representation, unverifiable partial data, or FTP transfer can require a retry from byte zero. A saved approval can bind the plan effect, paths, and transfer and storage limits. Use the same operation settings during execution and re-plan if changed data or paths invalidate the approval.

## Safe deletion and recovery

Release is scoped to workspace placements the program can safely identify. It preserves the pinned definition and remembers intentional release. Deleting requests changes Intent. Private cache removal requires an independent accessible copy measured against the expected Content, in addition to the cache's reference and link checks. During release or cache removal, mona protects the measured recovery file with a shared lock and the removal target with an exclusive lock. If verification or locking cannot establish a remaining copy, mona refuses removal. This protection coordinates mona operations on filesystems that support the required locks. An external manual symlink to a private cache object is undiscoverable. Keep private cache paths outside workflow inputs and use supported pool placements for links. Use `--recovery` to point to a separate accessible file and review the removal plan first.

Interrupted transfers and transactions have different local records. Keep the Snapshot, Pending record, Intent, and `.mona/` journals intact while resolving local failures. Retry a matching interrupted operation to let it recover, and use `rebuild --verify` for missing workspace evidence after recovery. Workspace recovery can reclaim staging entries it identifies by the journal and file identity. Keep unrecognized entries available for separate review. A rebuild does not adopt an unknown file as mona-owned. Publicly shared Snapshots should omit or redact sensitive descriptive fields even when the transport already excludes machine paths and credentials.
