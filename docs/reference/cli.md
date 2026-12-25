# CLI reference

Run `mona help COMMAND` (or `mona COMMAND --help`) for the accepted arguments. Use `mona --version` for the installed product version. `python -m mona` invokes the same CLI.

Global `--project DIRECTORY` selects a project explicitly. Otherwise project commands discover a project from the current directory upwards. Explicit standalone Snapshot commands use the current directory unless given a project or target. `--json` selects the [versioned result](json.md), and works before or after a command. `--save-report FILE` saves a complete CLI result to a new file for offline inspection. Input and output filenames and target arguments are resolved relative to the shell's working directory unless the command explicitly names a project-relative path.

The syntax below omits common flags listed at the end. Square brackets mark optional arguments and an ellipsis marks repeated operands.

## Projects and acquisition

| Command | Effect and options |
| --- | --- |
| `init [DIRECTORY]` | Start a project, creating the Intent. |
| `search SOURCE` | List archive distributions using metadata. Use `--details` to include archive observations and evidence such as read roles, builds, or checksum basis. Accepts source and execution policy options and detail pagination. |
| `add SOURCE...` | Declare requests. Set one `--key KEY` for one Source. Use `--output PATH` (`--out`) for a single file or `--placement DIRECTORY` (`--out-dir`) for a directory prefix. `--sha256 DIGEST` and `--md5 DIGEST` give expected checksums. Accepts source options and `--dry-run`. |
| `remove KEY...` | Remove requests from the Intent (use `--dry-run` for the preview). Use sync or update to reflect the reviewed change in the adopted definition. |
| `status [SNAPSHOT]` | Assess the intended scope, adopted inputs, and workspace with readily available evidence. A fast status does not hash all placed files. Undetermined intended totals remain unknown. Intentionally released inputs have a separate count. |
| `plan [SNAPSHOT]` | Estimate a named operation, defaulting to sync for a project or restore for an explicit Snapshot. Use `--operation resolve\|sync\|update\|restore\|materialize\|verify\|status\|public_verify\|resume`. For a saved approval use `--approve` with `--max-download-bytes BYTES`, optionally `--max-additional-storage-bytes BYTES` and `--max-temporary-bytes BYTES`. |
| `sync` or `get` | Acquire and pin declared data. Revise an adopted set explicitly. Use `--dry-run` to preview. |
| `resolve` | Adopt a resolved target set for staged acquisition. A Pending record can be created before the file bodies have been obtained. |
| `pending` | Inspect adopted membership and which selected files have pins. Supports scope and pagination. |
| `resume` | Continue acquisition of the adopted target set, promoting when fully pinned. Use `--dry-run` to preview. |
| `update` | Reevaluate adopted inputs and apply a revision. Use `--dry-run` for the preview, `--allow-content-change` when bytes may change, and repeatable `--rebind INPUT` for a unique Source replacement. Use repeatable `--rebind-member INPUT=MEMBER` to assign prior inputs to exact archive member paths in the same edited request when multiple replacements remain. Use `INPUT=ACCESSION#MEMBER` when an archive member path appears under multiple accessions. Both options require the replacement Source to supply the same bytes. `plan --operation update` accepts both options. |
| `restore SNAPSHOT` | Obtain and place pinned inputs using the standalone Snapshot. |
| `materialize SNAPSHOT --target DIRECTORY` | Place the selected fixed inputs. Use `--exact` to require the declared layout with verification. |
| `verify [SNAPSHOT]` | Measure placed files against their pins. Use `--details` for expected and measured size and SHA-256, availability, verification, and any verified alternate copies. Use `--offline` to forbid external connections. |
| `repair --input INPUT --backup RELATIVE_PATH` | Restore one changed project file and keep its changed bytes at an unused backup path. `--source FILE` supplies a verified separate copy. Supports execution policy, including `--offline`, and `--dry-run`. The backup parent must exist on the same filesystem as the changed file. |
| `upstream [SNAPSHOT]` or `inspect-upstream` | Observe archive changes without adopting them. |
| `report FILE` | Page through a previously saved result without repeating the original command. Use `--section diagnostics\|changes\|details`, `--limit N`, and `--cursor CURSOR`. |
| `diff [LEFT RIGHT]` | Inspect Intent and adopted state with no operands, compare a Snapshot to the workspace with one operand, or compare two Snapshots with two operands. A request named with `--request KEY` can be inspected even before its inputs are adopted. Accepts `--target DIRECTORY`, scope, and pagination. |

## Selections, Bindings, and analysis

| Command | Effect and options |
| --- | --- |
| `selection list`, `selection show NAME` | Read named groups. |
| `selection create NAME [MEMBER...]`, `selection set NAME [MEMBER...]` | Create or replace membership. |
| `selection add NAME MEMBER...`, `selection remove NAME MEMBER...` | Add or remove named members. |
| `selection rename NAME NEW_NAME`, `selection delete NAME` | Rename or delete a group. All Selection edits accept `--dry-run`. |
| `binding list`, `binding show NAME` | Read typed relationships (alias: `bind`). |
| `binding set NAME KIND ROLE=MEMBER...` | Write a relationship. Accepts `--sample-key KEY`, `--label TEXT`, `--dry-run`. |
| `binding delete NAME` | Delete a relationship. Accepts `--dry-run`. |
| `snapshot create OUTPUT [--snapshot SNAPSHOT]` | Save a new definition for an explicitly selected, completely pinned scope. Accepts scope flags. |
| `snapshot compare LEFT RIGHT` | Compare named definitions. Accepts scope and pagination. |
| `capture OUTPUT [--snapshot SNAPSHOT]` | Exact placement plus pinned definition and normalized listing. Accepts scope, policy, and placement flags. |
| `list [SNAPSHOT]` or `export [SNAPSHOT]` | Normalize inputs and relationships. Use `--table TABLE` to select one table, `--format tsv` for TSV output (`--format json` selects JSON), `--output DIRECTORY` for the complete bundle, and `--strict` to require a complete verified listing. Accepts scope and pagination. |

For Intent relationship edits, reference a stable request key, `request:KEY`, a member with `request:KEY#MEMBER`, or an existing resolved ID. Resolved paths and Run selectors can be used where they identify the intended member. A Binding's child must resolve unambiguously. See [schema and Binding rules](schemas.md).

## Adoption, sharing, and publication

| Command | Effect and options |
| --- | --- |
| `adopt PATH` | Preview adoption in place. With `--project DIRECTORY`, files must be within that project. The path restricts the scan and the project root receives the definition. Use `--apply` and optional `--snapshot OUTPUT`. Repeat `--metadata PATH` and `--column FIELD=COLUMN` for metadata. Choose `--format files\|csv\|tsv\|checksums\|fetchngs\|fetchngs-1\|fetchngs-2`. Repeat `--as-local PATH` or `--as-public PATH` for explicit disposition. `--allow-url-metadata` permits lookup of user-supplied URLs. Accepts execution policy and pagination. |
| `import SOURCE` | Copy a scoped definition from a Snapshot file, a project directory, or Git. Preview checks the selected destination paths, including any matching reusable files and occupied paths. Use `--prefix PATH` to relocate placements. For Git give a repository in place of the Snapshot operand, with `--git REF` and optional `--git-path PATH` (default `inputs.mona.json`). `--apply` adopts the result. `--dry-run` overrides apply. Accepts scope, policy, and pagination. |
| `import compare SOURCE` or `compare-import SOURCE` | Compare against the saved import base. Scope is resolved across the local and upstream definitions. Specify `--compare ID` with the imported base Snapshot ID when needed. Repeat `--take-upstream KEY` or `--keep-local KEY` for displayed in-scope fields. Accepts Git arguments, policy, and read-only pagination. Use `--apply` to commit the reviewed result. |
| `publish [SNAPSHOT]` | Preview or write a publication definition and verify supplied rebindings. Repeat `--rebind INPUT=URL` or `--rebind INPUT=SOURCE_JSON`, and repeat `--redact FIELD` where needed. With `--apply`, require a new `--output PATH`. `--dry-run` overrides apply. Accepts scope, policy, and pagination. |
| `verify-public SNAPSHOT` | Independently acquire from anonymous public Sources and verify. The scope must include at least one input. `--dry-run` estimates resources. `--output PATH` writes a report for a verification run. Accepts scope, policy, and pagination. |
| `catalog list`, `catalog show KEY`, `catalog snapshot KEY [OUTPUT]` | Browse packaged definitions, inspect a single entry, or save one. Catalog listing accepts `--category CATEGORY` and pagination. |

Publication redaction fields include `metadata.title`, `metadata.description`, `metadata.license_url`, `metadata.citations`, `source.metadata`, `source.metadata.FIELD`, `inputs.path`, `bindings.label`, `requests.keys`, `selections`, and `imports`.

## Workspace and storage

| Command | Effect and options |
| --- | --- |
| `rediscover DIRECTORY` | Measure files in the explicit search tree and report matching Content. `--apply` registers matches. `--apply --adopt-placement` adopts a uniquely matched project-relative layout. Accepts scope, policy, and pagination. |
| `release [INPUT...]` | Release authorized workspace placements while retaining the pins. Accepts `--dry-run`, scope and pagination. Specify inputs to limit removal to the intended paths. |
| `rebuild [SNAPSHOT]` | Reconstruct workspace metadata. Supports `--target DIRECTORY` and `--verify` to hash bytes. |
| `inventory DIRECTORY` | Hash files in the supplied scope. Repeat `--path RELPATH` for explicit paths or use `--recursive` for the directory tree. Accepts pagination. |
| `register [PATH...]` | Index measured files at their current locations. Use `--root DIRECTORY` to choose the registration root. Use one of `--list FILE`, `--checksums FILE`, or `--metadata FILE` in place of the positional paths. `--expected-sha256 DIGEST` applies to one explicit file. `--public` marks a registration as shared in the per-user index. Access and same-user reuse are described under storage configuration. Accepts `--dry-run` and pagination. |
| `cache usage` (`cache status`), `cache rebuild` | Report the private cache contents or reconstruct its index. |
| `cache verify [SHA256:BYTES...]` | Hash selected or all cache objects. Accepts pagination. |
| `cache remove SHA256:BYTES...` | Preview removal. Repeat `--recovery PATH` for extra recovery locations and use `--apply` to execute. Accepts pagination. |
| `pool list`, `pool add NAME DIRECTORY` | Show local pool configuration or register an existing directory. `--trusted` asserts a pool's administrator enforces read-only, immutable backing storage. |
| `pool verify NAME`, `pool rebuild NAME` | Verify pool contents or regenerate index entries from the existing inventory. |
| `pool update NAME PATH...`, `pool remove NAME` | Preview index change or removal of a local pool configuration. Use `--apply` to execute. Removing configuration leaves the pool bytes on disk. |

See [storage configuration, trust, and recovery](storage.md) for operational details.

## Common options

- For `search` and `add`, use `--provider NAME`, `--distribution NAME`, `--release NAME`, `--assembly ACCESSION`, and repeatable `--member NAME` (alias `--file`), `--run RUN`, `--sample SAMPLE`, `--include GLOB` (alias `--glob`), `--exclude GLOB`. Quote globs to let mona apply them. Provider-specific values are described under [public archives](providers.md).
- To set the operation scope, repeat `--selection NAME`, `--input ID|PATH|RUN|REQUEST`, `--request KEY`, `--path PATH`, `--run RUN`, `--sample SAMPLE`, and `--reference-set NAME` for the union to include. Repeat `--exclude-input ID|PATH|RUN|REQUEST` or `--exclude-selection NAME` to subtract. With no includes, use all inputs in the applicable definition. Scope by a Binding when you need all its supported members.
- Use `--offline` to forbid external connections. Use `--no-download` to allow metadata queries within a network-enabled run and forbid payload transfers. `--max-download-bytes BYTES` caps payload bytes read, `--allow-unknown-size` authorizes unknown-size transfers within a cap, and `--concurrency N` (alias `--jobs`) controls parallel transfers (default 4). `--no-cache` disables the private cache, `--no-cache-write` disables writes while permitting reuse, `--no-pools` skips shared pools, `--no-copy` prevents copy fallback, and `--allow-content-change` authorizes revisions where the operation supports them.
- Placement options include `--target DIRECTORY`, `--exact`, and `--method existing|copy|reflink|hardlink|symlink|registered`. The selector names indicate available placement types. Explicit `registered` can use a measured file in place in normal mode. Symlinks require a trusted read-only pool, and workspace hardlinks are rejected. See the [placement constraints](storage.md).
- Use `--approval ID` to apply a saved approval to a matching execution. Repeat the operation, scope, resource controls, and placement settings covered by the approval. Re-plan if the inputs, interpretation, or storage costs change. Daily sync and restore do not need a saved approval.
- With an explicit Snapshot operand or `--snapshot FILE`, use `--expected-snapshot-id ID` to require an externally supplied Snapshot ID. For `diff` with two Snapshot operands or `snapshot compare`, repeat the flag with one ID for each operand in order. Import also accepts an expected ID for a project directory or Git definition.
- Use `--details` for per-item rows and `--limit N` to choose a page size (default 100). Reuse `--cursor CURSOR` with the same read-only query or preview. For an operation that can write project state, save the complete result during the operation with `--save-report FILE` and page through it using `mona report`. `--save-report` and `--cursor` cannot be combined. A saved report cursor is valid for the same file contents and section.
