# Design decisions

These decisions apply to mona 0.8.0 and the v2.1 product specification. A change to a persisted schema, identity algorithm or contract must identify the affected vectors and consumers. The [requirements register](traceability-matrix.md) records the executable evidence.

## ADR-01 — Versioned Intent, Snapshot and environment state

**Accepted.** C01–C04, C10, C14, C17.

Keep user-controlled Intent in TOML, portable machine-generated Snapshot in JSON, environment state under `.mona/`, and read-only Upstream observations outside project metadata. Use separate identifiers for the package version, each schema namespace, and the canonicalization algorithm. Keep routine complete projects at two required shared files.

A portable immutable Snapshot records concrete Sources and Content so another researcher can restore fixed data independently of the Intent. Separate version axes permit software releases that do not change file meaning. The parser rejects unsupported schemas instead of interpreting them under unrelated rules.

## ADR-02 — Use independent Content, lineage and definition digests

**Accepted.** C05, C08–C09.

Use SHA-256 over exact bytes as Content identity, deterministic initial Logical Input IDs for lineage, a semantic Merkle forest for Dataset ID, and a digest of the complete portable definition for Snapshot ID. Use a full Intent fingerprint and per-request fingerprints to distinguish stable requests from edits. Use domain-framed RFC 8785 bytes for metadata identities and commit literal vectors as an interoperability contract.

A single digest cannot imply both research equivalence and portable definition equality. A Dataset digest must survive a route change, input ID regeneration in an independently authored definition, and a new file location. The Snapshot digest must detect those definition changes. Rehashing a file after a non-byte-preserving transformation yields a different Content identity regardless of its upstream accession.

## ADR-03 — Use typed forests and explicit projections

**Accepted.** C06–C08, C11.

Use multiparent membership only for Selections. Keep archive and filename-based read observations in Source metadata independently from declared analysis roles. Validate Binding as a typed rooted forest with explicit roles, a finite vocabulary and per-field identity rules. Preserve independent input occurrences even when they share Content. Represent an intentional partial Pair or reference projection in the validated type system.

Flat file sets miss changed pairings and duplicate usages. A general graph would complicate identity and permit ambiguous structures that the product does not require. A forest permits a bottom-up digest with bounded sorting and precise role checks. Display labels remain portable metadata while an explicitly adopted analysis sample key contributes to meaning.

## ADR-04 — Checkpoint adopted membership and journal shared transitions

**Accepted.** C04, C10–C12.

Persist adopted membership in Pending only while Content is still being pinned. Retain both the stable membership ID and current progress digest in Intent. Include adopted sizes and layout evidence in the portable Pending record. Use a prior Snapshot identity and a project transaction with pre/post document identities in a recovery journal to coordinate multi-document changes.

Searching Upstream on resume would change formally adopted membership as archives change. Treating part of a requested pair as an intentional singleton would distort the result. A missing or conflicting checkpoint is an explicit failure condition. Initial adoption, staged progress and final promotion must be independently safe, including a lost `.mona/` directory and an interrupted write. Use `ProjectJournal` as the sole reader and writer of `mona.project-transition/1`. Both CLI and Python Pending operations delegate to it. Reject unrecognized private journal formats before changing any project files.

## ADR-05 — Make cache evidence and filesystem ownership explicit

**Accepted.** C12–C16.

Resolve required content independently of store availability and reuse only when the relevant evidence supports it. Keep path and deletion authority in the private Workspace, treat stat observations as cheap observations, and publish each cached object only after verifying bytes. Static read-only pools serve consumers without shared write dependencies. Reconstructing a lost Workspace establishes availability and never infers destructive rights. Normal placement appends and fsyncs an ownership record before each file publication, then writes Workspace once per batch. Recovery revalidates device, inode and file SHA-256 before restoring ownership. Cleanup holds common inode locks so independent deletions cannot consume each other's verified recovery copies.

An old cache record cannot establish what a changing URL provides today. An existing file may belong to a researcher, and permission metadata alone cannot establish absence of modification propagation. A link or pool policy must preserve original files and other valid placements in the supported trust domain.

## ADR-06 — Use shared planning with optional semantic approval

**Accepted.** C10, C12, C15, C17.

Use one classification and planning model for status, synchronization, verification and restoration. Strict approval binds scope, content and structural changes, writes, and resource limits. Recheck at execution and admit equivalent operations that require less transfer. Stream transfers under a shared body-byte budget. Persist strict approval with the placement mode and method, rebind scope and resolution evidence digest. Generate human and structured representations from the same facts. Report committed effects separately from preflight observations. Save a complete result when the caller requests later pagination.

Matching a rendered plan would reject safe improvements and lack an explicit statement of permitted effects. Matching only its byte estimate could permit an unintended sample or destination. The CLI must support a normal operation without an approval artifact and report incomplete, unresolved and unknown outcomes explicitly.

## ADR-07 — Translate adoption provenance conservatively

**Accepted.** C01, C18–C20.

Keep provider services and fetchngs adapters independent of domain identities. Measure existing files during explicit adoption and carry only evidence supported by the selected metadata and measured bytes.

Prior files alone cannot establish author intent or public restorability. Separate ports allow storage, archive support and orchestration to be tested independently.

## ADR-08 — Verify public restoration independently of local availability

**Accepted.** C03, C10, C12–C13, C17.

Use strict Content verification with an isolated public registry, credential-free transfer clients and a fresh staging directory. Bind this execution to its approved write scope and body-byte limit. Report independent Source, Content and aggregate results, and keep time-dependent verification results outside Snapshot identity. A local input remains valid for use and cannot count as publicly restored until there is evidence from a public Source.

This permits reproducibility claims grounded in actual bytes. A permanently valid Snapshot may temporarily lack a working public distribution. Reports describe the observed time and scoped mechanism.

## ADR-09 — Compose application services through shared ports

**Accepted.** C12, C19–C20.

Define immutable domain types and service ports separately from concrete archive clients, filesystem access and user interfaces. Use `Context` and `ExecutionEngine` to compose providers, storage, the common diff and execution services. Boundary tests inject synthetic services, and CLI tests exercise the same composition through registered commands.

This preserves the separation established in Waves 1 and 2 while giving application operations one source of policy, state classification and result projection. Verify packaging through an installed wheel and run public catalog checks independently of routine tests.

## ADR-10 — Ship the v1 schemas

**User Override, 2026-12-12.** FR-48 and AT-38 are **N/A**. The override removes legacy format compatibility and migration, including format 6 and old lock files. C01–C04, C17 and C19 describe the supported contracts. Ship `mona.intent/1`, `mona.snapshot/1`, `mona.pending/1`, `mona.cli/1` and `mona.state/1`. Snapshot identity includes its schema and `mona-jcs-v1`. The committed v1 vectors fix the resulting canonical preimages and digest values.

Keep archive parsing, transfer and project locking in the v1 modules. The [regression inventory](regression-inventory.md) lists the archive, transfer and ownership behaviors retained in the integrated tests.

## Contract to decision index

| Contract | Architecture decisions |
| --- | --- |
| C01 Package and schema versions | ADR-01, ADR-10 |
| C02 Intent | ADR-01 |
| C03 Snapshot | ADR-01, ADR-08 |
| C04 Pending | ADR-04 |
| C05 Logical Input ID | ADR-02 |
| C06 Selection and Binding | ADR-03 |
| C07 Binding vocabulary | ADR-03 |
| C08 Identity and canonicalization | ADR-02, ADR-03 |
| C09 Request correspondence | ADR-02 |
| C10 State transitions | ADR-01, ADR-06 |
| C11 Partial acquisition | ADR-03, ADR-04 |
| C12 Planning and execution | ADR-06, ADR-09 |
| C13 Cache evidence | ADR-05, ADR-08 |
| C14 Ownership and release | ADR-05 |
| C15 Materialization | ADR-05, ADR-06 |
| C16 Shared pools | ADR-05 |
| C17 CLI and JSON | ADR-06 |
| C18 Adoption | ADR-07 |
| C19 Tests and CI | ADR-09 |
| C20 Module ownership and dependencies | ADR-09 |

## Independent review register

Commit identifiers in the review record refer to the local development revisions examined at the time.

Each review used a checkout of the branch at the cited revision. The last column records targeted remediation evidence and identifies the relevant cases in the [traceability matrix](traceability-matrix.md). The [verification record](traceability-matrix.md#verification-record) covers the integrated gates and their environment limits.

| Review and reviewed revision | Finding | Implemented change | Remediation evidence |
| --- | --- | --- | --- |
| Product — `663db34` | Three-way import accepted edits outside scope. Search omitted resolution evidence. Adoption could create a second project. Import missed destination occupancy and expected-ID checks for directories. Publication could claim verification with no Source check. | Resolve scope on both sides and reject out-of-scope effects. Expose detailed archive evidence. Keep subtree adoption within the explicit project. Preflight and recheck import destinations, compare expected IDs for all import forms, and report verified rebinding coverage separately. | `442df97`. The focused product, analysis, sharing and three-way tests passed 36 cases. FR-27, FR-30, FR-38, FR-40–43 and WF-15 name the cases. |
| State model — `d9f136a` | Layout-only edits could adopt upstream changes. Refresh discarded an adopted path. Release blocked explicit revisions. Pending size drift was undetected. Repair, measured evidence, scoped diff, expected IDs and resume preview were incomplete. | Preserve accepted membership, layout and known sizes. Keep acquisition separate from released placement. Expose expected and measured values and verify a replacement before preserving changed bytes in a backup. Add request-scope diff, expected-ID validation and strict Pending checks to preview and execution. | `45d8a4f`, `663db34`. The original state and Workspace subset passed 32 cases. The follow-up state, publishing and sharing subset passed 52. FR-02, FR-06, FR-09–10, FR-12, FR-49 and AT-48 name CLI regressions. |
| Identity — `a2347a4` | Archive role observations changed Dataset identity across acquisition histories. Explicit reassociation failed for a member of a multi-member request. Normalized tables lost plural GEO ancestry. | Record observations separately from typed analysis roles. Preserve lineage for uniquely resolved or explicitly mapped, same-byte rebindings. Preserve all GEO origins in JSON and TSV and retain fixed identity vectors. | `9417baf`. The isolated identity, CLI, resolution and provider run passed 309 cases. FR-13, FR-33, FR-35 and AT-42–44 name regressions. |
| Reproducibility — `a2347a4` | Warm cache could override changed Ensembl BSD evidence. Empty-scope public verification reported success. | Match current Source checksum and block evidence throughout acquisition. Restore existing pins independently. Reject an empty verification scope and require independent GET for a real zero-byte file. | `35c27d3`. The broader storage, resolution and CLI subset passed 370 cases. The final evidence subset passed 37. FR-18, FR-43, AT-34 and AT-49 name CLI regressions. |
| Data safety — `d9f136a` | Concurrent releases could delete both final copies. Hard interruption before normal placement publication leaked a full staged copy. | Hold a common inode lock on candidate and verified recovery copies through deletion. Journal ownership of staged files and remove only matching abandoned objects during recovery. Preserve original files and any unverified replacements. | `a351710`. The isolated storage and CLI subset passed 215 cases, including nine copy-safety cases. FR-11, FR-36, NFR-03 and AT-54 name regressions. Linux fixtures cover process exit and local advisory locks. |
| Performance — `a351710` | Placement created a directory that blocked later transfer. Execution repeated metadata and data reads and reopened pool indexes. Initial benchmark coverage needed post-fix and unrelated-index controls. | Separate staging scopes. Use a fresh implicit plan, one checked placement read when evidence permits, and indexed batching with identity and generation checks. Repeat the synthetic suite after these changes and add a pool check with fixed hits and unrelated entries. | `0573326` passed 37 targeted cases. FR-23, FR-26, FR-36, NFR-04, AT-36 and BM-07 link tests and recorded measurements. |
| UX and agent — `9417baf` | Cursors could replay writes. Reports mixed preflight and applied effects. Status used incomplete totals and suggested syncing intentional releases. Human preview could print every diagnostic. | Check cursors before dispatch and page persisted reports. Preserve committed receipts, keep assessments separate, and expose unresolved scope and releases explicitly. Render both outputs from the same bounded diagnostic preview and counts. | `0241fa3`, `a742579`. The broader CLI and selected workflow subset passed 44 cases. FR-07, FR-45–46, WF-12 and AT-35 name regressions. |
| Maintenance — `0573326` | SIGINT escaped the JSON boundary. Tests read the caller's HOME/XDG config and a benchmark switched from the installed wheel to Git source. Release gates omitted required checks. macOS CI omitted real cross-filesystem coverage. Services crossed private transport interfaces and Pending had two journal engines. The review noted the declared SOCKS extra. | Return one interruption result with exit 130. Isolate user paths, exercise the installed interpreter without Git metadata, gate releases on an exact verified SHA and provision a second filesystem in CI. Share anonymous transport primitives. Keep the Pending Python interface backed by the same project transaction and validation as the CLI. User Override retains the dependency extra. Anonymous operations ignore ambient proxy and credential settings. | `366982e`, `f059aab`, `709c6e1`, `a742579`, `cb12871`, `39a1e40`, `a8145f7`. The related transport and journal runs passed 413 and 613 cases respectively. Linux real-filesystem cases and local workflow validation passed. NFR-07, AT-22, AT-54 and the benchmark harness link coverage. The [verification record](traceability-matrix.md#verification-record) records later transport and transaction checks. |

Public documentation and examples were updated together at `d73a183`. Six executable documentation examples and 50 examples and reviewed workflow cases passed on Linux. The bounded UCSC acquisition is recorded with the [documentation verification](traceability-matrix.md#documentation-example).

## Contract changes during integration

| Finding | Implemented decision | Test |
| --- | --- | --- |
| An adopted membership ID alone cannot detect replacement with obsolete pinning progress. | Check the record ID as well as the membership ID, and use both in approval. | `tests/core/test_pending.py`, `tests/contracts/test_shared_ports.py`. |
| A project interrupted between document changes needs an ordered recovery record tied to specific files. | Record expected states under the project lock and validate paths with descriptor-relative operations. Recover known transitions through the composed storage service. | `tests/storage/test_journal.py`, `tests/e2e/test_storage_resilience.py`. |
| An upstream response may link one Run to several GEO records. | Preserve the origin links, use scope and recorded evidence to select members, and return partial results when sample attribution remains ambiguous. | `tests/sources/test_sources_integration.py`. |
| Source and checksum changes can invalidate reuse even when an old cache entry matches earlier bytes. | Establish current distribution evidence before choosing storage. Retain recorded Ensembl block counts with BSD sums, and use SHA-256 and size for Content identity. | `tests/e2e/test_research_lifecycle_workflows.py`, `tests/storage/test_transfer.py`. |
| An archive report can name biological pairs without identifying which transferred file is each mate. | Keep role and pairing evidence explicit and preserve unknown roles when the evidence cannot select a mate. Preserve deliberate single-end and unpaired roles in Dataset identity. | `tests/e2e/test_workflows_acceptance.py`, `tests/core/test_identity.py`. |
| A strict approval can become stale even when an advertised body size is unchanged. | Persist resolution evidence with the scoped Content expectations, allowed writes and execution settings. Reject expanded effects and allow verified transfer savings. | `tests/resolution/test_approval_evidence.py`, `tests/e2e/test_storage.py`. |
| Warm stores and environment credentials can mask public distribution problems. | Re-resolve concrete Sources and stream public bytes in an isolated run. Leave the result outside Snapshot identity. | `tests/e2e/test_acceptance_contracts.py`, `tests/resolution/test_publishing.py`. |
| A large normal placement rewrote all Workspace records for each file. | Journal per-file publication intent and write Workspace once after the batch, with verified recovery for interrupted publication. | `tests/storage/test_placement_batch.py`. |
