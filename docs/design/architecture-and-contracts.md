# Architecture and contracts

The numbered contracts describe mona 0.8.0 under the mona Product Architecture & Complete Implementation Mandate, v2.1. The [design decisions](design-decisions.md) explain the choices behind the contracts. The [traceability matrix](traceability-matrix.md) records implementation, tests, documentation and observed results.

## C01 — Package and schema versions

The `mona-biodata` distribution exposes `mona.cli:main` as `mona` on Python 3.11 and newer. Runtime dependencies are `httpx[socks]>=0.28.1,<1` and `tomlkit>=0.11.1`. Release metadata uses `0.8.0`. Schema and canonicalization identifiers evolve independently of package versions. The user explicitly kept the HTTPX SOCKS extra in the distribution contract. Public metadata, Git and transfer connections do not consult ambient proxies or credentials. `pyproject.toml` defines the entry point and dependencies. `mona.core.versions` defines the schema identifiers.

## C02 — Intent file

The editable UTF-8 TOML file `mona.toml` carries `schema = "mona.intent/1"`. Unknown schemas and fields fail validation. Standard tables are `[[requests]]`, `[[selections]]`, and `[[bindings]]`. The machine-managed root fields `pending_id` and `pending_record_id` defined in C04 either occur together or are both omitted. Reads and edits use `tomlkit` and preserve unrelated syntax, ordering and comments.

| Request field | Meaning |
| --- | --- |
| `key`, `provider` | Required stable user-visible request key and provider name. |
| `accession`, `distribution`, `release`, `assembly` | Provider selection for public archive requests. Versioned references can use release and assembly selectors. |
| `url`, `path` | Stable URL or project-relative path. `url` and `local` require their respective field. Snapshot requests require exactly one location. |
| `placement`, `output` | Optional directory prefix or exact relative file placement. They are mutually exclusive. |
| `members`, `runs`, `samples`, `include`, `exclude` | Optional unordered selectors. Reject duplicate elements. |
| `expected_checksums` | Optional one-file expectations with SHA-256 or MD5. |
| `snapshot_id`, `snapshot_selections`, `git_ref`, `git_path` | Optional import constraints. Resolve moving Git refs to concrete commits before importing. |

Reference selector spelling is normalized before request and Intent fingerprints. Explicitly pinning an assembly version can change a selector. Pending verifies a matching adopted Source using recorded assembly, accession and release evidence. A request can select many concrete files from a discovery response. Selection members and Binding leaf references accept resolved Logical Input IDs and declarative `request:<key>` or `request:<key>#<member>` references. `Intent.resolve_relationships` expands adopted request membership. A Binding reference must identify one input and a Selection reference may identify several. Unknown fields, duplicate keys, dangling references and incompatible placement settings fail validation.

```toml
schema = "mona.intent/1"

[[requests]]
key = "reads"
provider = "ena"
accession = "SRR123456"
distribution = "ena_fastq"
placement = "data/reads"
```

The example illustrates declaration syntax and makes no claim about the supplied accession. The core module `mona.core.intent` owns parsing, serialization, edits, `Intent.fingerprint`, `Intent.with_pending`, and semantic comparison through `Intent.changes_from`. `Intent` can refer to external or evolving selectors. Snapshot preserves concrete Sources and request correspondence.

## C03 — Snapshot file

A shareable `*.mona.json` document has `schema: "mona.snapshot/1"` and `canonicalization: "mona-jcs-v1"`. `inputs.mona.json` is the conventional current Snapshot. CLI operations scoped to a standalone Snapshot ignore surrounding project discovery. A complete named analysis Snapshot is immutable and can be reused without the original directory or Intent.

| Required root fields | Meaning |
| --- | --- |
| `schema`, `canonicalization` | Independent schema and algorithm selectors. |
| `snapshot_id`, `dataset_id`, `intent_fingerprint` | Typed digests defined in C08–C09. |
| `inputs` | Logical Inputs with unique IDs, safe destinations, concrete Sources and fixed `content`. |
| `requests` | Request correspondence records with `key`, `fingerprint`, `members`, and optional `layout`. Layout stores adopted relative `paths` keyed by input ID, as well as the declaration's applicable `placement` or `output`. Publication strips internal layout hints. |
| `selections`, `bindings` | Shared selection definitions and typed Binding forest. These fields may be empty. |
| `metadata` | Allowlisted optional `title`, `description`, `license_url`, `citations`. Citation supports `title`, `doi` and `url`. |
| `imports` | Scoped provenance. `snapshot_id` and adopted input mappings are recorded alongside an optional stable repository `url` and a concrete Git `commit` when loaded from Git. |

Each input stores `id`, `path`, `sources`, `role`, and `content: {"sha256": "<hex>", "size": <bytes>}`. A Source stores `provider` and, where applicable, `accession`, `distribution`, `member`, `url`, `metadata`, or `checksums`. Provider names are lowercase identifiers. A public archive Source requires the concrete accession, distribution and relative member path. A `url` Source requires a portable URL and omits archive coordinates. A `local` Source only carries `provider` and denotes data that must be supplied separately. Archive Sources can redetermine a temporary transfer location at runtime. A definition with a provider name unknown to the installed provider registry remains valid if it has concrete distribution coordinates. During restore the registry reports an unsupported provider and can continue through other authorized Sources. An input can list several Sources, and distinct inputs may reference identical Content. The Source checksum map admits lowercase hexadecimal `md5`, `sha1`, `sha256`, and `sha512`. A pinned Content SHA-256 must agree with any recorded Source SHA-256. Storage services validate other algorithms by measuring bytes. A numbered Ensembl Source can carry `bsd_checksum` with a numeric `checksum` and a count of `blocks` of 1,024 bytes. Transfer validates both fields independently of SHA-256. The BSD sum alone cannot authorize reuse or establish Content identity.

Source metadata accepts `archive_sample`, `assembly`, `assembly_accession`, `bioproject`, `biosample`, `concept_accession`, `experiment`, `file_format`, `geo_sample`, `geo_series`, `library_layout`, `organism`, `pair_key`, `pair_basis`, `read_role`, `read_role_basis`, `release`, `run`, `title`, and `version`. The `read_role_basis` field admits `archive`, `filename`, or `unknown` and requires `read_role`. The optional `geo_samples` and `geo_series_accessions` arrays preserve all recorded links independently of a singular selected or established sample or series. A shared run with ambiguous sample attribution can report a partial resolution. `library_layout` is single-end, paired-end, or unknown. When provided, `pair_key` and `pair_basis` preserve the archived or inferred pairing evidence. Dataset ID derives read semantics from the validated Logical Input and Binding.

An import input mapping stores `source_input_id`, `target_input_id`, and a `fingerprints` object for available base fields. Keys are `content`, `sources`, `path`, `role`, `selections`, `bindings`. `import_field_fingerprint(name, value)` computes `D("import-base", [name, value])` over the normalized field. Three-way comparison can make definitive claims only about fields with a base fingerprint. Base information is scoped to imported definitions. A complete Snapshot remains restorable after its source project disappears.

`mona.resolution.sharing` copies selected fixed values and keeps the comparison base for explicit three-way diffs. Import verifies accessible existing destinations in preview and rechecks them under the transaction before applying changes. Matching regular files can be reused. Occupied or unsafe destinations fail with `path_conflict`. Three-way diff resolves paths, input IDs and Selections on either side through the recorded correspondence. Application refuses keys or Binding effects outside the selected scope. `mona.resolution.git` resolves a requested Git ref to a concrete commit before reading named files. Remote imports use filtered Git protocol v2 and bound individual objects to 32 MiB and packs to 128 MiB. The import does not execute repository code or check out unrelated files.

Readers decode strict UTF-8, validate all fields, reject unknown schema versions, duplicate keys and IDs, invalid references, ambiguous placements and incomplete Content, then recompute both identities and compare them with the supplied values. A caller can supply an externally received ID through `--expected-snapshot-id ID`. Direct commands return `invalid_snapshot` for a mismatch before creating a restore target or requesting data. To compare two Snapshots, specify the option twice in operand order. Import validates the same expectation for a file, project directory or Git definition, and reports `identity_mismatch` on mismatch. Readers reject altered definitions and never rewrite them. A valid new digest identifies a definition without authenticating its author. Saved metadata cannot include environment paths, tokens, temporary access URLs, live transfer locations, local verification histories, executable content, or unresolved high-level selectors. User-authored descriptive text must remain portable and receive a disclosure review before publication.

## C04 — Pending resolution and lifecycle

`mona.pending.json` declares `schema: "mona.pending/1"` and `canonicalization: "mona-jcs-v1"`. It carries the concrete adopted scope and shares the Snapshot `inputs`, `requests`, `selections`, `bindings`, `metadata` and `imports` representations. An unpinned input omits `content`. The record stores `intent_fingerprint`, `base_snapshot_id` (`null` on first adoption), `pending_id`, and `record_id`. Optional `adopted_sizes` maps input IDs to the nonnegative byte sizes known when membership was adopted. Both Pending digests cover these sizes. Acquisition checks the adopted expectation against renewed metadata and the delivered body. Published definitions omit the request layout hints, and local source names can be recovered from a matching Intent. The Pending schema carries its own identity. The membership ID is stable over pinning progress, while the record ID covers the fixed Content already captured. `Intent.pending_id` holds the membership ID and `Intent.pending_record_id` holds the record ID. Both fields are excluded from the semantic Intent fingerprint. Verify both markers to reject a reversion of just the Pending document to an obsolete progress record with the same membership. The Pending reader refuses mismatches with the expected Intent, adopted membership or base Snapshot. The Snapshot reader refuses this schema.

| Condition | Required shared files | Permitted transition |
| --- | --- | --- |
| Intent only | `mona.toml` | Resolve and explicitly adopt concrete membership. |
| First partial pin | Intent plus Pending | Continue with exactly the adopted Sources and members. |
| Partial update | Intent, previous complete Snapshot, Pending | Continue pinning without replacing the previous complete Snapshot. |
| Full pin, some placements missing | Intent and complete Snapshot | Materialize or verify only the requested Workspace scope. |
| Complete commit | Intent and new complete Snapshot | Clear the Pending marker and the obsolete Pending record. |

Missing Pending when Intent points to it, unexpected Pending, changed Intent, changed base Snapshot, or altered membership blocks normal continuation. `resume`, `resume --dry-run` and `plan --operation resume` all report `pending_missing` when no adopted record exists. Previews write neither definition nor placement. Cache loss never triggers a new upstream discovery of adopted membership. `PendingResolution` validates, pins and projects adopted members. For CLI execution, `mona.resolution.pending.PendingController` loads and commits the record through the `mona.storage.journal.ProjectJournal` transaction. The Python `PendingProject` and `ProjectResolution` interfaces remain available. `PendingProject` delegates its `read`, `begin`, `pin` and `recover` operations to the same controller and project transaction as the CLI. `StorageService.recover` identifies the outstanding project, placement, release or exact restore journal and delegates to its transaction owner.

The project journal lives at `.mona/pending-transition.json` and uses `mona.project-transition/1`. It binds raw document observations with SHA-256 and records the authorized replacements/removals before applying them under the project lock. The transaction uses operations relative to an open directory descriptor and refuses symlink traversal. For initial adoption and progress it writes Pending before Intent references it. For final promotion it writes the new Snapshot, clears the Intent markers and removes Pending. Before completing a recovered promotion with Pending still available, it verifies the promoted definition against the adopted inputs and checks the final Intent markers and fingerprint. A recovery reads the recorded preconditions and replacements before any further change. An unrecognized project-journal schema returns `transaction_conflict` through `StorageService.recover` and preserves the journal and project bytes. Without local recovery evidence, mismatched shared files produce an explicit conflict and leave adopted membership unchanged.

## C05 — Logical Input ID generation and inheritance

An input is one logical occurrence. Each `LogicalInputOrigin` supplies its stable `request_key`, normalized concrete Source, project-relative path, and optional `occurrence_key`. For a remote input, the initial identity uses provider and concrete locator. For a local input, the original relative path supplies a deterministic locator when no explicit occurrence key is present. An explicit occurrence key represents a distinct logical use of the same distribution member. Reject duplicate occurrences in an ID-generation batch and use distinct request or occurrence keys for independent logical uses. The initial ID uses the same versioned digest framing as the other core identities.

`initial_logical_input_id` and `initial_logical_input_ids` cannot depend on time, API row order, host or random IDs. `choose_logical_input_id` accepts the previous IDs, validated matches supplied by the resolution engine and, when present, an explicitly selected prior ID. A unique match or a valid explicit correspondence inherits the established ID after a move, layout edit, Source rebind, or byte revision. An ambiguous match reports `AmbiguousLogicalInput`. When evidence is absent, the resolution engine represents addition/removal or unresolved correspondence and never guesses continuity. `mona update --rebind INPUT` identifies a prior input when exactly one new distribution remains unmatched. Use repeatable `--rebind-member INPUT=MEMBER` for explicit correspondences within an edited request, optionally qualifying its member as `ACCESSION#MEMBER`. The planner checks the full match set for conflicts and binds the associations to strict approval. Rebinding verifies the replacement's bytes against the existing pin. Content changes require `mona update --allow-content-change` and an applicable target that protects older bytes.

## C06 — Selection and Binding contracts

A Selection stores a name and a duplicate-free set of Logical Input IDs. Selection names are unique within their definition. One input can belong to many Selections. Editing, renaming or removing a Selection leaves the Dataset identity unchanged as long as the inputs and Bindings remain unchanged. Creating a new Snapshot from a Selection projects the input set and its Binding forest. No Selection name confers biological or analytical semantics.

A Binding stores `id`, `kind`, `children`, and optional `sample_key` or `label`. A child stores `role` and `ref`. Each reference identifies a Binding node or Logical Input. Node and input identifiers must be distinct and each input occurrence or Binding node has at most one parent. Reject unresolved references, cycles, multiple parents, self-reference, unexpected attributes, and role/type/cardinality mismatches. Unbound Logical Inputs are independent root leaves. Separate occurrences of the same Content retain valid multiplicity.

## C07 — Binding vocabulary, attributes and projections

| Kind | Child roles and cardinalities | Order | Explicit subset projection |
| --- | --- | --- | --- |
| `Sample` | One or more `run` children of kind `Run`. | Unordered | Keep retained Runs and the original optional `sample_key`. |
| `Run` | One or more children from `pair` (`Pair` or `PartialPair`), `unpaired` (`Unpaired`), `technical` (`TechnicalRead`), or `file` (input). | Unordered | Keep surviving children. |
| `Pair` | Exactly one `R1` input and one `R2` input. | Distinguished by role | Retain both or project to `PartialPair`. |
| `PartialPair` | Exactly one `R1` or `R2` input. | Distinguished by role | Preserve the retained original role. |
| `Unpaired` | Exactly one `read` input. | Single child | Keep when its input remains. |
| `ReferenceSet` | One `genome` input. Zero or more `annotation`, `auxiliary`, `index`, `transcriptome`, or `dictionary` inputs. | Unordered | If any child is removed and at least one remains, project to `PartialReferenceSet`. |
| `PartialReferenceSet` | Zero or one `genome` input and the same optional roles as `ReferenceSet`, with at least one retained input. | Unordered | Keep surviving inputs and original roles. |
| `TechnicalRead` | At least one `technical` or `index` input. | Unordered | Keep surviving inputs and original roles. |
| `GenericGroup` | At least one `member` reference to an input or Binding. | Unordered | Keep surviving members. |
| `OrderedGroup` | At least one `member` reference to an input or Binding. | Specified order | Keep surviving members in their initial relative order. |

`kind`, edge `role`, descendant structure, `sample_key` on `Sample`, and specified child order contribute to Dataset ID. `Binding.id`, `Child.ref` as a string, and `label` serve as reference or display fields. The resolved child behind `ref` contributes its digest. Logical Input `role` contributes at its leaf, `path`, `id`, and `sources` do not. `member` and `file` are generic edge roles. For typed leaf roles an explicit input role agrees with the edge role or is the default `file`, with the `Unpaired` variants defined below. Identical descendants with different references preserve multiplicity. Repeating the same child reference is invalid. Source metadata, including archive sample and Run IDs, never substitutes for a user-adopted `sample_key`.

Logical Input roles are `file`, `R1`, `R2`, `unpaired`, `single`, `read`, `technical`, `unknown`, `genome`, `annotation`, `auxiliary`, `index`, `transcriptome`, and `dictionary`. When a leaf appears under `Unpaired`, resolve `file` and `read` to `read` and keep explicit `single` and `unpaired` distinct in Dataset identity. Source role evidence and input roles remain distinct fields. New unbound occurrences use the default logical role `file`. The planner preserves an established logical role across a Source rebind or Content revision. Archive and filename-based role and pairing observations stay in Source metadata. An explicit Binding can declare different analysis roles. Normalized JSON and TSV expose every GEO origin in `source_geo_origins` with `logical_input_id`, `source_index`, `accession_type` and `accession`.

`validate_forest` validates all roots and internal nodes. `project_bindings` first requires a valid complete *structure* and an explicit set of retained Logical Input IDs. It drops empty branches, preserves surviving roles and emits a valid forest. An unfinished download cannot be represented as an intentionally selected subset unless the caller explicitly changes the selection scope. A fully specified pair with one unavailable required input still fails complete Snapshot construction.

## C08 — Identity and canonicalization

The canonical wire name `mona-jcs-v1` fixes the product schema's semantic normalization and the JSON encoding below. Reproduce the committed vectors across platforms and supported Python versions. Domain digests use explicit type and version framing to prevent interpretation across identity types.

Write `D(domain, value)` for `domain + ":sha256:" + lowercase_hex(SHA256(JCS([domain, value])))`. Here optional coordinates used as hash inputs can be `null` even if the corresponding wire field is omitted.

- **Content ID.** Derive from the lowercase SHA-256 of exact file bytes, independent of names, compression interpretation, and location. Store size independently as a nonnegative exact byte count. A byte count or provider MD5 can corroborate identity without replacing SHA-256. Recompression is a Content change.
- **Dataset ID.** Compute a bottom-up Merkle forest from leaf Content IDs and roles. Compute internal nodes from kind, allowed semantic attributes, and child edge roles and hashes. Sort unordered child digests and roots, retain multiplicity, and keep specified order in `OrderedGroup`. Exclude path, Source, request history, display text, Selection definitions and local object IDs. The traversal and associated sorting have a target bound of `O(B + N log N)`, where `B` is the size of relevant metadata and `N` counts inputs and Binding nodes.
- **Snapshot ID.** Hash all validated, semantically normalized Snapshot fields except `snapshot_id` itself, including Dataset ID and concrete provenance. Sort inputs and Bindings by ID, requests by key, Selections by name, request members by ID, and imported member mappings by target ID using raw UTF-16 code unit order. Sort Selection members by their ASCII IDs, and unordered Binding children by `(role, ref)`. Sort Sources, imports and citations by their canonical JSON bytes. Preserve child order for `OrderedGroup`. Representation whitespace and object key order do not change identity. Neither derived local verification state nor provider temporary access information participates.
- **Intent fingerprints.** Use a full document digest and a digest per request, after semantic normalization as defined in C09. The two optional Pending markers are outside both calculations.

| Identifier | Exact digest input |
| --- | --- |
| Content | `sha256:` followed by lowercase hex of SHA-256 over raw bytes. |
| Logical Input | `D("mona.logical-input/1", [request_key, occurrence_key_or_null, coordinates])`. Archive coordinates are `[provider, accession, distribution, member]`. Direct URL coordinates are `[provider, url]`. Local coordinates are `[provider, initial_path]`, with `null` replacing `initial_path` if an occurrence key was supplied. |
| Dataset leaf | `D("mona.dataset.leaf/1", [content_id, effective_role])`. Use the input `role` for root leaves, group members, and generic Run files. Otherwise use the typed edge role, preserving explicit `single` or `unpaired` on an `Unpaired` `read` edge. |
| Dataset Binding | `D("mona.dataset.binding/1", [kind, sample_key_or_null, [[child_role, child_digest], ...]])`. Sort unordered children lexicographically by `(child_role, child_digest)`. |
| Dataset | `D("mona.dataset/1", sorted_root_digests)`, including repeated roots. |
| Snapshot | `D("snapshot", snapshot_object_without_snapshot_id)`. |
| Pending membership and record | `D("pending", pending_object_without_ids_or_input_content)` and `D("pending-record", complete_pending_record_without_record_id)`. |

`mona.core.canonical` generates [RFC 8785 JCS](https://www.rfc-editor.org/rfc/rfc8785.html) bytes with the standard library. It emits UTF-8 without a BOM or trailing newline, sorts object properties by raw UTF-16 code units, preserves Unicode code points without normalization, preserves array order and multiplicity, and emits the ECMAScript shortest finite IEEE 754 binary64 spelling. Domain integer fields require nonnegative exact integers no larger than `2^53 - 1`. General number parsing rejects nonfinite values, numeric underflow to zero for a nonzero literal, and oversized integer spellings that change under binary64 conversion, except for the canonical binary64 spelling. Invalid Unicode scalars and I-JSON noncharacters are rejected. Duplicate JSON keys are invalid at any depth. JSON schema omission differs from explicit `null` and only the fields whose schema admits null can carry it. See [RFC 8259](https://www.rfc-editor.org/rfc/rfc8259.html) for the wire grammar.

Lexical paths use canonical relative `/` syntax with no empty, `.` or `..` component, absolute path, backslash, drive syntax, control character, DOS device name or Windows-unsafe component. Placement paths additionally reserve project metadata names and internal directories. Absolute paths, authentication, environment-derived settings and temporary URLs are private to the corresponding operation or environment. Identifier integrity cannot establish signer authenticity. File writes and Workspace observation check the filesystem separately from lexical validation.

## C09 — Intent fingerprint and request correspondence

Intent is normalized from the semantic TOML document before hashing. Discard comments, typography and the `pending_id` and `pending_record_id` markers. A request fingerprint is `D("request", request_object)` over the `key`, `provider`, and specified nonempty fields. Sort unordered selectors and lowercase checksum hex. The full fingerprint is `D("intent", intent_object)`. Its object contains `schema`, `requests` by key, `selections` by name, and `bindings` by ID. The arrays are present even when empty. Sort Selection membership by reference string and unordered Binding children by `(role, ref)`. Intent array sorting compares Unicode code points. JCS separately sorts JSON object keys by UTF-16 code units. Retain semantically ordered edges. A request record pairs its stable key and fingerprint with its adopted member IDs. This permits incremental resolution and distinguishes changes to selectors, Sources, placement constraints, Selections and Bindings. Do not collapse requests into an undifferentiated bag of member IDs. Metadata/relocation validation may refresh a concrete Source location without rerunning a high-level selector. Use the Pending member list or Snapshot mapping to restore the formally adopted membership.

Provider adapters discover and resolve concrete members, with explicit reasons for unavailable data and unknown metadata. They distinguish archive Sample, Experiment, Run, distribution, member, stated role and inferred role. The core Pending check rejects contradictions with placement, checksums, known provider/accession evidence, explicitly selected members and available Run/Sample/distribution metadata. Supported archive links, such as GEO and NCBI reads resolving to ENA members, carry origin evidence and remain valid. The planner replies to a layout-only edit with the previously adopted concrete members and their new paths. It keeps an explicitly adopted path on refresh unless the declaration changes its layout. Changed or missing upstream membership stays outside a layout-only update. `mona.contracts.sources` defines the selector and evidence types. Provider implementations under `mona.sources` interpret selectors and establish concrete membership. Pins and caches do not fill gaps in provider evidence for new mutable requests.

## C10 — Four state transitions and differences

| Comparison | Evidence and result |
| --- | --- |
| Intent ↔ Snapshot | Request and selection changes, Source rebind, content revision, placement and Binding edits, additions/removals, unresolved correspondence. |
| Snapshot ↔ Workspace | Existing or missing placement, verified or unverified bytes, moved file, explicit release, conflicts, opaque results and remediation options. |
| Snapshot ↔ Upstream | Same or changed location, updated metadata, changed or missing Content, unavailable sources and inconclusive evidence. |
| Snapshot ↔ Snapshot | Stable Logical Input matches and explicit changes in Content, Sources, placement, membership and Bindings. Independently compare Dataset IDs across histories. |
| Workspace ↔ Content Store | Verified reuse, provisional evidence, transfer requirements and safe placement strategies. |

An Intent edit changes only that document until members are adopted and inputs are pinned. Scoped diff can identify a declared request before it has a pin. An intentional release suppresses routine placement. An explicit revision can acquire a new pin for a released input, while the released path remains absent until explicit restoration. `Pending` is a checkpoint between Intent and a complete Snapshot. Workspace availability and verification remain independent of pinning, and Upstream investigation is read-only. A confirmed Source rebind preserves Content, logical lineage and Dataset identity. A content revision requires explicit adoption of different bytes and creates a new Snapshot. Workspace repair restores the pinned Content without a new Snapshot. Unknown correspondence or conflict must produce a diagnostic. Read-only investigations and listings consume the shared classification logic.

## C11 — Partial acquisition and partial pinning

Distinguish selection completeness, fixed Content, local availability, byte verification and public restorability. Explicitly adopt the whole selected membership before transferring a subset. Preserve every adopted member in Pending until every required input is pinned. Report selected, pinned and materialized totals separately. A saved subset Snapshot is allowed only for a deliberately scoped selection with valid projected Bindings and fully fixed Content for that subset. Resume uses the original adopted membership and reuses complete Content. A previous complete Snapshot stays available until a complete replacement is committed. Planned selection removal, Workspace release and garbage collection remain separate operations. `mona.resolution.execution` commits sync transitions through the project transaction. `mona.storage.service` coordinates transfers and placement for the resulting scope.

## C12 — Common planning and execution contract

`mona.application.context.Context` composes the provider registry, cache, configured pools, registrations and transfer engine. Tests inject a provider transport, staging root and approval root at the same composition entry point. `mona.application.engine.ExecutionEngine` then connects those services to `UnifiedDiffEngine`, `ResolutionPlanner`, `SyncExecutor`, `PendingController` and `IndependentPublicVerifier`. Resolution uses the storage and source contracts for capacity, evidence and actual writes. The provider obtains fresh metadata when needed and exposes a concrete runtime locator. An expired transfer location stays outside Source identity. The same diff engine supplies planning and upstream comparisons.

| Plan component | Required interpretation |
| --- | --- |
| Scope and target | Operation, Intent fingerprint, base Snapshot, adopted member identities, permitted Content and Binding changes, intended placements and allowed writes. |
| Per-input assessment | Requested and pinned status, Content and concrete Source, Workspace state, compatible reuse/transfer and placement, unknowns, conflicts and typed reasons. |
| Aggregate sizes | Count logical inputs separately from unique Content. Report logical bytes, unique bytes, bytes available from Workspace and stores, needed transfer bytes, estimated additional physical storage and temporary space. Distinguish unknown sizes from zero. |
| Runtime policy | Offline, disable new download or caches, read-only stores, permitted placement strategies, Content revision guard, transfer and storage constraints, concurrency and explicit approval where requested. |

Planning can read trusted metadata and direct index entries. It has no body downloads, membership adoption, metadata/Workspace writes, full content hashing, or recursive cache/pool scans. Offline operation forbids DNS and external connections. Plans are deterministic for equal semantic scopes and equal environment observations. Every transfer, including retries, charges actual received body bytes against one thread-safe operation budget. When a limit applies, unknown expected size is rejected by default, overruns stop delivery, and incomplete bytes remain private to staging. Preserve successfully verified Content from independent transfers even if another input fails.

Normal execution uses the same planning logic internally. An implicit invocation refreshes the project revision, builds one coherent metadata plan and then resolves live locators for actual transfers. Strict approval revalidates an earlier plan against current evidence. Planning reuses indexed lookups for fixed Content and fans results out to its logical occurrences. Optional strict approval revalidates selected inputs, concrete distribution identity, expected Intent and base, Content/Binding changes, destination and write scope, and resource caps. Reducing transfers through a verified cache hit retains approval when all semantic effects and limits still match. Reject different members, destinations, unapproved revisions, new write locations and transfer overruns. Apply all metadata mutations under project transaction rules. Approvals bind intent and limits, allowing informational fields or eligible transfer paths to change safely. The CLI approval store persists the placement mode and method, explicit Source rebindings and the resolution evidence digest with the semantic plan and caps. The executor passes the authorized write scopes, capacity limits and shared body-byte budget to storage. Independent placement staging and transfer staging have distinct write purposes. Transfer verifies ownership and private permissions on its staging directory. On a streaming overrun, detecting excess data can consume a final probe byte before rejecting the transfer. HTTP resume checks the saved effective URL, strong ETag, Content-Range and partial SHA-256. FTP retries from the beginning.

`PlanSemantics.id` uses `D("plan", ...)` over operation, input scope with all/include/exclude, Intent fingerprint, base Snapshot ID, both Pending IDs, the intended target, request-to-member records, and each input's ID, request, role, Sources, path, transition, prior and expected identity. Include Bindings, Selections and `WriteScope` with authorized root, paths, recursion and purpose. The purpose distinguishes materialization, project metadata, staging and Content Store writes. Exclude hardware, free space, cache availability and estimates. `Plan` rejects inconsistencies between these values and the resolved inputs. `ApprovalLimits` separately constrains transfer, additional physical allocation and temporary storage. The executor compares this semantic contract and those limits with observed state immediately before writes or transfers. `ProjectFiles.protected_paths` and `validate_write_scopes` reject unsafe overlaps, including case/normalization aliases. `ProjectTransaction.begin` takes the authorized write scopes for revalidation.

## C13 — Content Store and evidence

Establish the required Content or concrete distribution before choosing an acquisition method. Read-only lookup returns evidence and transport options alongside typed unknown or unavailable states.

`ChecksumEvidence` and Source use the same `CHECKSUM_LENGTHS` allowlist for `md5`, `sha1`, `sha256` and `sha512`. Each checksum observation identifies its basis, such as current metadata, a prior record, measured bytes or a user's constraint. A SHA-1 or MD5 provider value can support a reuse decision when corroborated by the evidence below. Content pins always retain exact SHA-256 and size.

| Identity evidence | Reuse rule |
| --- | --- |
| Fixed SHA-256 and size | Reuse a matching available object. Strict verification measures the bytes. No provider query is needed solely to choose a valid store hit. |
| Fresh authoritative distribution checksum/size | Correlate it with verified bytes in a compatible acquisition record. Validate the actual object when required by the assurance level. |
| Prior observation of an immutable distribution | Require stable version/member, previous measured SHA-256, and current evidence that the concrete distribution has retained its identity. |
| Unpinned mutable URL with old cache entry | Resolve independently using fresh evidence or fetch the current bytes. The old cache entry alone cannot resolve this request. |
| Name, accession without member identity, or size match | Present as possible reuse that needs stronger evidence. |

The personal cache uses SHA-256 object keys such as `objects/sha256/<first-two-hex>/<full-lowercase-hex>`. It may be disabled, read-only or placed outside a project. Index mappings and acquisition evidence remain separate from Content values. Proven transfer results move to verified object storage using serialized per-Content publication. Acquisition evidence includes the current BSD sum and block count when provided. Changes in these values trigger fresh validation of unpinned requests. A fixed pin remains restorable by exact SHA-256 and size. The storage port's `evidence_from_pin` checks which expectations a fixed Content pin can establish without I/O. `verify_evidence` validates the supplied expectations together against one measured read when byte evidence is needed. Pool verification batches lookups against a current index generation and detects index replacement. Git files do not record cache paths or stat information. External file registrations keep original files in place and validate them against the registered identity when strict evidence is required. Private data may enter a shared pool or index only with explicit authorization. The registration database is per user, so projects under the same account can reuse its verified eligible paths. Filesystem permissions and separate store locations govern account isolation. Corrupt content is isolated from normal reuse. Safe cleanup preserves live references and known sole non-recoverable copies.

Public verification uses the same strict byte comparison and transfer budget with an isolated execution context. `IndependentPublicVerifier.for_execution` binds the public-only registry and transfer capabilities to the requested policy and staging directory. The metadata and Git clients use the shared anonymous HTTPX adapter with `trust_env=False`. Public DNS checks, numeric-address connections and the requested Host, TLS hostname and SNI use shared primitives in `mona.transport`. Body transport owns HTTP representation validation, range resume and FTP streaming. No private stores, existing Workspace, external registrations, or private credentials participate. Emit per-Source results, per-Content public availability, and whole-selection restorability in a separate report. Reject an empty verification scope with `invalid_selection`. An actual empty file within a nonempty scope still requires independent retrieval. Publication reports `proposed_rebinding_source_count`, `verified_rebinding_source_count` and `verification_scope` for the publication operation. That scope is `none`, `rebindings` or `full_output`. Use `verify-public` on the resulting definition for a separate whole-selection verdict. `Available`, `Verified`, and `Publicly restored and verified` are independent claims.

## C14 — Workspace ownership, inventory and release

`.mona/workspace.json` declares `mona.state/1` and records `snapshot_id` and `entries`. Each entry gives `input_id`, `path`, `availability`, `verification`, `ownership`, and `released`. The optional `placement` identifies the method. Optional `file_identity` retains decimal strings for `device`, `inode`, `size`, `mtime_ns` and `ctime_ns`. Use stat evidence only for fast revalidation. Complete verification measures size and SHA-256. Additional `.mona/` environment state can hold registered-file indexes, transaction recovery, and resumable transfer state, under environment-only namespaces. Exclude all of it from portable files and Git.

Rebuild from validated Snapshot paths and current files. Inspect only named paths with safe path traversal and without following untrusted symlinks. An optional strict rebuild measures bytes, while the default cheap pass inspects sizes. Rebuild may recover availability but cannot establish prior ownership or recreate a previous release decision without evidence. Ownership becomes unknown and rebuild never authorizes destructive file changes. An objective inventory hashes scoped files and records normalized paths, sizes, SHA-256 values and an inventory digest. It never infers archive identity or Binding.

| Operation | Authorized change |
| --- | --- |
| Remove membership or a Selection | Edit definition only. Preserve other memberships and all files. |
| Remove request | Edit Intent. Preserve prior Snapshot and local files until the corresponding explicit operations. |
| Release placement | Remove only a proven mona-controlled placement with a valid safety basis. Retain the dependency, pin, and explicit per-environment release record. Protect original, unknown, changed or sole non-recoverable copies. |
| Restore released input | Explicitly rematerialize selected inputs. Unrelated updates do not undo release. |
| Cache cleanup | Remove safely reclaimable store objects only. Preserve foreign files, other environments' links and shared read-only pools. |

Run `mona verify --details` for each failed input's expected and measured size and digest and any verified alternatives. `mona repair --input ID_OR_PATH_OR_REQUEST --backup RELATIVE_PATH [--source FILE] [--offline] [--dry-run]` selects a single input. It verifies the replacement against the pin and preserves the original bytes at the specified new backup path. The backup parent must exist on the affected filesystem. Without `--source`, repair can select an eligible verified alternative. Dry-run reports the intended effects and byte cost.

Cache cleanup and release coordinate using advisory locks on file inodes. The operation takes an exclusive lock for deletion and holds a shared lock on a verified replacement copy through commit. If contention makes a copy unavailable as evidence, the operation cannot use it to authorize deletion. Project and transfer staging files are excluded as durable recovery copies.

Resolve every target in a batch before writing. Before staging, the transaction and materialization services reject equality and ancestor/descendant conflicts between data placements and every affected metadata file, including arbitrary named `*.mona.json` files outside the default reserved names. Discover moved files only in explicitly authorized search roots or registered indexes and verify identity before reassociation. A physical relocation changes neither Snapshot nor Dataset. An adopted logical placement edit changes Snapshot ID and preserves Dataset ID.

## C15 — One materialization service

`Materializer` consumes a complete Snapshot or an explicitly selected pinned subset, selected input IDs, target root and `ExecutionPolicy`. The execution `PlacementConstraints` retain authorized write scopes, additional physical allocation and temporary storage caps, including when the service changes placement method. Plan Content and placements once. Pass the same selected set and Binding projection to the saved analysis Snapshot, normalized list and exact materialization. A target may be independent of a project, including for standalone use or concurrent old and new analysis versions.

Normal mode preserves unrelated destinations, accepts verified matches and adds only missing inputs. Exact mode requires a safe empty or managed dedicated target, rejects unrelated entries, and makes completeness visible only after success. Both modes use the same path guards, Content lookup, verifier, transfer service and copy/CoW/link strategy. Normal placement records the staging directory and staged file identities, fsyncs the ownership record before publishing the file and checkpoints Workspace once per batch. Recovery compares device, inode and SHA-256 before restoring ownership and only removes abandoned staging files whose recorded identities still match. Exact placement publishes the complete staged tree and checks the dedicated target's ownership and metadata before changing it. Copying, cloning or linking verifies eligible fixed data during its final use. Unpinned inputs and alternative Source evidence must satisfy the applicable checks before a new pin is accepted. Prefer safe reuse and copy-on-write with capability tests. Use safe links only in a controlled trust domain where modifying an analysis file cannot corrupt other materialized or cached bytes. Check multi-filesystem and no-copy policies before placement. Do not create a separate durable analysis-view object.

## C16 — Shared pools and external storage

Consult an ordered list of explicitly configured read-only pools alongside personal cache and registered files. Per-user cache, pool configuration and standalone approvals resolve through `XDG_CACHE_HOME`, `XDG_CONFIG_HOME` and `XDG_STATE_HOME` with home directory fallbacks. Transfer staging follows the system temporary root, which can be selected with `TMPDIR`. See the [storage settings](../reference/storage.md#configuration) for paths and defaults. Each pool exposes a static index keyed by Content ID with validated byte sizes and relative object locations. Use bounded index lookup and never follow an untrusted path outside the configured root. Consumers neither rewrite the index nor require global write locks in the shared directory. Pinning and strict verification are the same as for personal cache and workspace files. Record whether the source was a trusted pool or externally registered file in local operational evidence only.

Dedicated operator commands create or update a staged pool generation, generate and validate its index, verify the bytes and switch active index generations atomically. Readers see a completed generation. Keep private and writable holdings outside a shared pool by default. An offline compute job can reuse objects without DNS, index writes, or repeated scans of unrelated files. When no pool is available, follow the same policy and choose another verified source, an authorized transfer or a clear unavailable result.

## C17 — CLI operations and the JSON envelope

Render human output and JSON/TSV from the same operation results. `mona.cli/1` is the JSON output schema. It yields exactly one envelope on stdout, including failure cases, and sends progress to stderr. Reports can return summary fields without per-input details and expose requested, scoped details separately. Preserve distinctions among success, partial completion, unknown/unresolved state and failure. Unknown amounts are represented explicitly and never converted to zero. Diagnostics include a stable error code, a human-readable message, affected input when known, and retryability when it can be estimated. `mona.contracts.cli` owns the operation enum, status, encoding and exit-code mapping. `mona.contracts.diagnostics.ErrorCode` owns the stable code registry.

| Envelope key | Wire value |
| --- | --- |
| `schema` | `mona.cli/1` |
| `operation` | A stable operation identifier defined in `mona.contracts.cli`. |
| `status` | `success` (exit 0), `failed` (exit 1, exit 2 for `invalid_argument`, or exit 130 for `interrupted`), `partial` (exit 3), `unresolved` (exit 4), `unknown` (exit 5). |
| `summary` | Object with operation-specific normalized facts and totals. |
| `details` | `null` or `{items, next_cursor}`. |
| `delta` | `null` or `{before, after, changes}`. |
| `diagnostics` | Array of objects with `code`, `message`, `severity`, `logical_input_id`, `request_key`, and `retryable`. Unknown IDs and retryability use `null`. |

Inline JSON caps diagnostics and change previews at 50 rows apiece. The summary includes the complete counts and reports truncation. For a complete result, `--save-report FILE` writes a full envelope at a new path. `mona report FILE --section SECTION` pages through `diagnostics`, `changes` or `details` using cursors tied to the bytes of that report and its selected section. The original operation's status and exit code appear in the report query summary. The query operates on the saved result without re-running the original command. Live cursors can repeat read-only commands and previews. The CLI rejects a cursor on a mutation or body-retrieval invocation before dispatch.

Execution `delta.changes` reports committed definition and Workspace effects. Placement receipts survive a later checkpoint failure. Assessment rows report `phase: "assessment"` and their own count. Status returns null intended totals when membership remains unresolved. `intended_scope_resolved` and `assessed.scope` describe which current Snapshot or Pending inputs the assessment covers. Intentionally released inputs have a separate count and an optional scoped restore. A SIGINT returns one `failed` envelope with diagnostic `interrupted` and exit 130. Recorded recovery evidence remains available to the next operation.

`mona.cli` dispatches through `mona.application.arguments` and the application command modules. The [CLI reference](../reference/cli.md) lists invocation syntax, flags and examples. The [JSON reference](../reference/json.md) describes the wire fields. The normal public acquisition uses `mona init`, `mona add`, and `mona sync`. A standalone restore uses `mona restore <snapshot>` in the receiving directory. Both paths choose the plan internally and use the default cache unless explicitly directed otherwise.

### Stable error codes

| Code | Meaning |
| --- | --- |
| `invalid_argument` | Invocation syntax, option value or option combination is invalid. |
| `invalid_intent` | An Intent field, reference or declaration fails validation. |
| `invalid_snapshot` | The complete definition fails schema or referential validation. |
| `unsupported_schema` | The input declares an unsupported format or version. |
| `unsupported_provider` | The installed registry cannot resolve or restore the portable Source provider. |
| `identity_mismatch` | A recomputed or expected identifier disagrees with the declared value. |
| `invalid_path` | A path is invalid for the scoped operation. |
| `invalid_binding` | A role, parent relationship, reference or Binding type is invalid. |
| `invalid_selection` | A Selection definition or selected membership is invalid. |
| `target_not_found` | A requested target is absent. |
| `source_unavailable` | The selected Source cannot currently provide the required member. |
| `source_ambiguous` | Available evidence does not select a unique Source. |
| `source_changed` | The Source differs from last accepted evidence. |
| `source_unverified` | The required Source identity has not been established. |
| `resolution_incomplete` | Part of the intended scope remains unresolved or cannot be adopted. |
| `unpinned_input` | An operation requires fixed Content for an input that remains unpinned. |
| `content_missing` | Required fixed Content cannot be found using authorized methods. |
| `content_mismatch` | The measured bytes disagree with an expected digest or size. |
| `content_change_requires_approval` | Replacing fixed Content requires an explicit revision decision. |
| `local_content_required` | Independent provision is required for a local input. |
| `path_conflict` | A destination is occupied or two authorized writes overlap. |
| `ownership_unknown` | There is insufficient evidence to modify an existing file. |
| `last_known_copy` | The operation would remove the only known nonrecoverable copy. |
| `privacy_restriction` | Policy disallows disclosure or placement in the requested destination. |
| `cache_corrupt` | A stored object fails verification or store integrity constraints. |
| `pool_untrusted` | The pool or index falls outside the configured trust rules. |
| `offline` | The operation requires an external connection forbidden by offline mode. |
| `download_disabled` | The execution policy disallows a required data transfer. |
| `copy_disabled` | The execution policy disallows the required full copy. |
| `budget_exceeded` | The planned or runtime resource use exceeds an authorized cap. |
| `unknown_size` | An unresolved size blocks admission under the transfer policy. |
| `transfer_failed` | A transfer fails without producing usable verified bytes. |
| `transfer_interrupted` | A transfer ended before its body was complete. |
| `interrupted` | SIGINT interrupted the invocation. |
| `transfer_representation_changed` | A resume attempt cannot continue the same remote bytes. |
| `approval_required` | The operation requires a prior explicit authorization. |
| `approval_mismatch` | Observed scope or resource use falls outside the approval. |
| `project_changed` | Project metadata differs from what the operation read. |
| `transaction_conflict` | Another writer or conflicting transaction state blocks execution. |
| `recovery_required` | A known interrupted operation requires safe recovery before execution. |
| `pending_missing` | Intent points to a pending file that is absent. |
| `pending_conflict` | Pending identity, adopted membership, Intent or base Snapshot is inconsistent. |
| `import_conflict` | Imported definitions conflict with existing identity, layout or ownership. |
| `import_base_missing` | The required comparison base is unavailable. |
| `public_restore_failed` | A requested independent public restoration did not verify. |
| `permission_denied` | Required filesystem or service permissions are unavailable. |
| `io_error` | An I/O operation fails without a more specific classification. |
| `internal_error` | An unexpected internal failure prevents completion. |

These values belong to the `mona.cli/1` contract. Human wording can evolve independently. Larger operations may use strict planning, bounded execution and separately retrieved details.

## C18 — Adoption of existing data

Explicit adoption reads an objective inventory and measures scoped files at their original paths. With `--project STUDY`, an adopted path must be within the selected project and must not traverse a symlink. The command scans its specified subtree and attaches Intent and Snapshots to the selected project. Publish archive provenance only when concrete distribution evidence supports the match. Retain local files at their original paths and represent unknown public provenance as separate local provision. A verification performed against archive metadata during adoption is independent of later public restoration from freshly obtained bytes.

## C19 — Tests, continuous integration and measurements

| Layer | Executable evidence |
| --- | --- |
| Core and contracts | `tests/core/` covers strict schemas, Workspace rebuild, canonical JSON, role projection, ordering and multiplicity. `tests/fixtures/core/vectors-v1.json` fixes the expected canonical preimages and identities for AT-53. `tests/contracts/` checks DTOs, ports and the public envelope. |
| Services | `tests/storage/`, `tests/sources/`, and `tests/resolution/` cover transfer, cache and file ownership, recorded archive responses, independent public verification, source changes and faults. The [regression inventory](regression-inventory.md) records the retained archive, transfer and ownership behaviors. |
| CLI | `tests/e2e/` uses isolated files, stores and loopback archives for the 15 workflows, 17-step lifecycle and injected faults. `tests/e2e/test_documentation_examples.py` runs documented commands. |
| Distribution | `tests/test_catalog_distribution.py` validates catalog resources and release metadata. `scripts/smoke-catalog.py` exercises the catalog with a separate bounded public restore and verification run. |
| Evaluation | `benchmarks/run.py` generates and measures synthetic workloads. `benchmarks/README.md` describes workloads, counters, environment records and measurement limits. |

`.github/workflows/verify.yml` defines Linux and macOS jobs at minimum and current dependency versions, Ruff, and the strict documentation build. Installed-wheel suites use `python -I -m pytest -o pythonpath= tests`. CI supplies a second writable filesystem through `MONA_TEST_CROSS_FS_DIR`, using `/dev/shm` on Linux and a mounted APFS image on macOS. Tests isolate HOME and XDG roots outside individual project fixtures. Routine tests use synthetic bytes, saved responses and localhost, and benchmark tests exercise the interpreter's installed package in that mode. GitHub Release and PyPI jobs require the shared verification workflow for the exact commit they publish. The [verification record](traceability-matrix.md#verification-record) names the environments actually exercised.

## C20 — Module ownership and dependency graph

| Layer | Responsibility and dependency |
| --- | --- |
| `src/mona/core/` | Owns portable schemas, persistence primitives and identity. Uses the standard library and `tomlkit`. |
| `src/mona/contracts/` | Defines shared types, ports, policies, write scopes and diagnostic values using core types. |
| `src/mona/storage/` | Implements placement, transfer, verified Content reuse and project transaction services against shared ports. |
| `src/mona/sources/` | Implements the registry, archive adapters, distribution and locator evidence, and existing-file adoption using core and contract types. |
| `src/mona/transport.py` | Supplies scoped anonymous connection and retry primitives used by provider metadata, Git and body transport. |
| `src/mona/resolution/` | Coordinates diff, planning, approvals, Sync, Pending, normalized listing, capture, sharing, publishing and independent verification. Uses injected storage and provider capabilities. |
| `src/mona/application/`, `src/mona/cli.py` | Compose concrete services, parse commands and render the common results. |
| `docs/`, `catalog/`, packaging and CI | Describe, ship and validate the CLI and its packaged definitions. |
| `benchmarks/` | Exercises the installed application and the identity routines against explicit scenarios. |

The delivery order follows these dependencies. Wave 1 established core and contracts. Wave 2 implemented storage, provider and resolution services against those interfaces. Wave 3 composed the services and verified them through the CLI. Wave 4 verified user documentation, catalog, distributions and benchmark workloads. The [delivery register](traceability-matrix.md#delivery-register) records how the integration and review depend on those changes.
