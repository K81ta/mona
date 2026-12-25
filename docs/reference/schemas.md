# Project schemas and identity

The product version printed by `mona --version` is independent of the schema identifier in each file. Commit Intent and deliberately saved Snapshots as appropriate for the study. Treat Pending records as portable acquisition checkpoints and `.mona/` as machine-specific state.

## Intent (`mona.toml`)

```toml
schema = "mona.intent/1"

[[requests]]
key = "mitochondria"
provider = "url"
url = "https://hgdownload.soe.ucsc.edu/goldenPath/hg38/chromosomes/chrM.fa.gz"
output = "reference/chrM.fa.gz"
expected_checksums = { sha256 = "4f7735feca8d21054553df68ce6bdca8f188dbcc5f4fba9a5778393be6446581" }

[[selections]]
name = "tutorial"
members = ["request:mitochondria"]
```

| Fields | Meaning |
| --- | --- |
| `key`, `provider` | Required unique request key and normalized provider name. Reuse a request key when deliberately revising the same declared input. |
| `accession`, `distribution`, `release`, `assembly` | Provider-specific archive coordinates or selectors. |
| `members`, `runs`, `samples`, `include`, `exclude` | String arrays for exact members, Runs, sample identifiers, and glob filters. Archive selectors use their provider's known namespaces. |
| `url`, `path` | A portable URL for URL requests, a project-relative path for local requests, or one of the two for an imported Snapshot request. |
| `placement`, `output` | Relative directory prefix or single-file destination, respectively. |
| `expected_checksums` | Expected digests, keyed by `md5`, `sha1`, `sha256`, or `sha512`. Evidence until measured. |
| `snapshot_id`, `snapshot_selections`, `git_ref`, `git_path` | Provenance and selection for Snapshot requests. Git request fields require a URL. |

Intent also permits `[[bindings]]` with `id`, `kind`, optional `sample_key` or `label`, and `children = [{role = "...", ref = "..."}]`. A Selection has `name` and `members`. A relationship reference can name an existing input or Binding ID where valid, or use `request:KEY` or `request:KEY#MEMBER` for unresolved request references. Empty collection fields may be omitted. `pending_id` and `pending_record_id` appear together when acquisition is in progress.

## Snapshot (`*.mona.json`)

The required top-level keys are `schema` (`mona.snapshot/1`), `canonicalization` (`mona-jcs-v1`), `snapshot_id`, `dataset_id`, `intent_fingerprint`, `inputs`, `requests`, `selections`, `bindings`, `metadata`, and `imports`. Empty lists and an empty metadata object are valid where there are no entries.

- `inputs[]` has `id`, `path`, `role`, a nonempty `sources[]`, and a `content` object with `sha256` and integer `size`. SHA-256 is lower-case hex. Size is the raw file size in bytes. Input roles are `file`, `R1`, `R2`, `unpaired`, `single`, `read`, `technical`, `unknown`, `genome`, `annotation`, `auxiliary`, `index`, `transcriptome`, and `dictionary`.
- A Source has `provider`. `local` declares separately provided Content and uses that field alone. `url` has a portable `url`. Other Sources carry exact `accession`, `distribution`, and `member`, and may include a portable `url`. Allowed evidence fields are `checksums`, `bsd_checksum` (object with `checksum` and `blocks`), `geo_samples`, `geo_series_accessions`, and `metadata`.
- Source `metadata` accepts `archive_sample`, `assembly`, `assembly_accession`, `bioproject`, `biosample`, `concept_accession`, `experiment`, `file_format`, `geo_sample`, `geo_series`, `library_layout`, `organism`, `pair_basis`, `pair_key`, `read_role`, `read_role_basis`, `release`, `run`, `title`, and `version`. Read role and pair basis can report `archive`, `filename`, or `unknown`. `pair_basis` and `pair_key` appear together for mates. Library layout choices are `single_end`, `paired_end`, and `unknown`.
- `requests[]` records the `key`, request `fingerprint`, and resolved `members` (input IDs). Across requests the members cover exactly the input IDs. A request resolution can also record `layout`, with `paths` mapping member input IDs to their adopted provider-relative paths before applying the declared prefix or output. The `placement` and `output` fields can be null and are mutually exclusive when set. Project Snapshots use this evidence to preserve membership across layout edits. Publication omits the internal `layout` field. `selections[]` consists of `name` and member input IDs. `bindings[]` records `id`, `kind`, optional `sample_key`/ `label`, and child `{role, ref}` pairs.
- Snapshot `metadata` permits optional `title`, `description`, `license_url`, and `citations` (each has `title` and optional `doi` or `url`). `imports[]` records `snapshot_id`, optional `url` and `commit`, and member entries with `source_input_id`, `target_input_id`, and field `fingerprints`. Those field keys can include `content`, `sources`, `path`, `role`, `selections`, and `bindings`.

Paths use portable slash-separated components within a project. Avoid empty, dot, and parent components, reserved metadata paths, drive letters, case or Unicode aliases, and overlapping file and directory placements. Sources cannot carry credentials, loopback URLs, or private local absolute paths. Omit absent optional Source fields. The reader validates the definition and recomputes both IDs. Use `--expected-snapshot-id` with an ID you received separately to require a particular definition. Create a new Snapshot through the CLI to make an intentional change.

### Binding structure

Every input or Binding has at most one parent Binding. Cycles, duplicate edges, missing children, and conflicting leaf roles are invalid. Named Selections can reuse the same member across multiple Selections.

| Kind | Child roles and requirements |
| --- | --- |
| `Sample` | `run` edges to Runs. Only this kind accepts `sample_key`. |
| `Run` | `pair` to a Pair or PartialPair, `unpaired` to an Unpaired group, `technical` to a TechnicalRead, or `file` to a Logical Input. |
| `Pair` | Exactly one `R1` and one `R2` Logical Input. |
| `PartialPair` | Exactly one `R1` or `R2` Logical Input. |
| `Unpaired` | One `read` Logical Input. |
| `TechnicalRead` | Logical Inputs in the `technical` or `index` roles. |
| `ReferenceSet` | Exactly one `genome`, with optional `annotation`, `auxiliary`, `index`, `transcriptome`, and `dictionary`. A PartialReferenceSet can have zero or one `genome`. |
| `GenericGroup`, `OrderedGroup` | `member` edges to Bindings or Logical Inputs. Only OrderedGroup preserves listed order as part of Dataset identity. |

Projection onto a subset retains surviving Binding structure and represents incomplete pairs and reference sets with the partial kinds. Check that required analysis roles remain after filtering.

## Pending record (`mona.pending.json`)

A `mona.pending/1` record has `canonicalization = mona-jcs-v1` and the same data keys as a Snapshot. It carries `pending_id`, `record_id`, and `base_snapshot_id` (possibly null) in place of Snapshot and Dataset IDs. At least one input in this format lacks a Content pin and omits `content`. Optional `adopted_sizes` maps input IDs to known byte sizes at adoption. mona preserves these sizes during resume and rejects contradictory evidence. The scope ID identifies the adopted target, including known sizes, without Content pins. The record ID covers the evolving pins. mona checks both identifiers, the matching Intent, and the base Snapshot. Once all inputs have pins, the record is promoted to a complete Snapshot.

## Workspace state (`.mona/workspace.json`)

Local `mona.state/1` contains `schema`, `snapshot_id`, and `entries`. An entry has `input_id`, `path`, `availability` (`available`, `missing`, `conflict`, `unknown`), `verification` (`verified`, `mismatch`, `not_checked`, `unknown`), `ownership` (`unknown`, `user`, `mona`), and `released`. Optional fields include `placement` and `file_identity` (`device`, `inode`, `size`, `mtime_ns`, and `ctime_ns` as decimal strings). Preserve local journal files while recovering interrupted operations. Rebuild lost state with `mona rebuild ... --verify`. Previous ownership requires its original evidence.

## Normalization and identifiers

mona uses strict UTF-8 JSON and RFC 8785 canonical serialization for identity calculations, with `mona-jcs-v1` rules that normalize typed collections first. Object properties sort by UTF-16 code units. Canonical serialization removes insignificant whitespace, uses JSON string escaping, and requires finite numbers representable under the contract. Contract counts and sizes are integers from 0 through `2^53 - 1`. Duplicate object keys are invalid. The readable presentation of a Snapshot can differ from the bytes used for its identity.

For domain-separated hashes, the text ID is `DOMAIN:sha256:HEX` where `HEX` is SHA-256 of the canonical array `[DOMAIN, payload]`.

| Value | Identity calculation |
| --- | --- |
| Content | The SHA-256 of unchanged file bytes gives `sha256:HEX`. Verify the measured size as well. |
| Logical Input | Initially use domain `mona.logical-input/1` with `[request key, occurrence key or null, source coordinates]`. Use provider, accession, distribution, and member for archive Sources. Use provider and URL for `url`. Use `["local", path or null]` for local Sources, choosing null when an occurrence key distinguishes the input. After adoption, retain the ID for a proven continuation. Treat ambiguous identity as an error. |
| Request and Intent | Hash normalized request fields under `request`. Hash the typed Intent projection under `intent`, excluding Pending identifiers, TOML comments, whitespace, and ordering of set-like fields. |
| Dataset | Hash leaf payloads `[Content ID, effective role]` under `mona.dataset.leaf/1`. Hash Binding payloads `[kind, sample key or null, [[child role, child hash], ...]]` under `mona.dataset.binding/1`. Sort unordered children by role and hash. Hash the sorted root hash multiset under `mona.dataset/1`. Include repeated occurrences. |
| Snapshot | Hash the normalized object under `snapshot`, including Dataset ID and all Snapshot fields except `snapshot_id`. Sort keyed arrays by identifier and set-like arrays deterministically. Whitespace and property ordering do not affect the ID. |
| Pending | Hash the normalized Pending payload without ID fields or Content pins under `pending`. Hash the record, including `pending_id` and its Content pins but excluding `record_id`, under `pending-record`. |

Renamed paths, another Source, or changed descriptive metadata can change the Snapshot ID while preserving the Dataset ID. Changing an input's bytes, multiplicity, effective role, Binding topology, or Sample key changes the Dataset ID. There is no decompression or biological equivalence step.
