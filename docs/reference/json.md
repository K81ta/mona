# JSON results and diagnostics

Use `--json` to receive one UTF-8 JSON document followed by a newline on stdout. Progress and logs are separate. `mona list --format json` selects the same envelope. `mona list --format tsv` writes a TSV table to stdout and cannot be combined with JSON mode.

```json
{
  "schema": "mona.cli/1",
  "operation": "invocation",
  "status": "failed",
  "summary": {"diagnostic_count": 1, "diagnostic_counts": {"invalid_argument": 1}, "diagnostics_truncated": false},
  "details": null,
  "delta": null,
  "diagnostics": [{
    "code": "invalid_argument",
    "message": "Invalid command arguments. Run mona help or mona help COMMAND.",
    "severity": "error",
    "logical_input_id": null,
    "request_key": null,
    "retryable": null
  }]
}
```

## Envelope

- `operation` is the normalized snake-case operation. `add` and `remove` use `intent_edit`, `diff` and `snapshot compare` use `snapshot_compare`, `upstream` uses `inspect_upstream`, and `snapshot create` uses `snapshot_create`. Global help, version, and parser errors use `invocation`.
- `status` and the exit code describe execution. Inspect result fields such as `summary.completeness` before assuming an analysis can proceed.
- `summary` contains operation-specific aggregates. `diagnostic_count` and `diagnostic_counts` give complete totals, and `diagnostics_truncated` describes the inline preview. When available, `next_steps` suggests follow-up and `detail_count` gives the total detail rows. A null estimate is unknown or inapplicable for that operation. Use scope and completeness to interpret it. Zero represents a measured or computed zero. An external ID mismatch yields `invalid_snapshot` on direct Snapshot commands and `identity_mismatch` for import. On execution, `received_bytes` counts application payload bytes.
- `details` is null or an object with `items` and `next_cursor`. Use `--details`, `--limit`, and `--cursor` as accepted by the command. Default page size is 100. `summary.details_truncated` indicates that more rows remain after the page. Keep the read-only query and its state stable while paginating.
- `delta` is null or has `before`, `after`, and `changes`. `summary.delta_change_count` gives the complete count. For acquisition and placement executions, `delta.changes` records effects actually applied, with `committed_definition` or `committed_workspace` as the comparison. Examples include `placement_installed` and `placement_restored` for the `workspace.placement` field. Preflight comparisons appear as detail rows with `phase: "assessment"` and are counted in `summary.assessment_changes`. Detailed committed changes have `phase: "committed"`. `summary.changes_truncated` reports whether the inline preview omitted rows or shortened an unusually large row. A shortened row gives `row_truncated`, its original `row_bytes`, and applicable identifiers. Default detail pages can use the same compact row form and report `summary.detail_rows_truncated`. When a field comparison reports `known`, `present`, and `value`, interpret unknown, absent, explicit null, and concrete values separately.
- `diagnostics` is an array of records with a stable `code`, English `message`, `severity` (`info`, `warning`, or `error`), nullable `logical_input_id` and `request_key`, and nullable boolean `retryable`. Use the code and affected input for automation. The English prose can change.

## Status, verification, and publication summaries

- For `status`, intended input and byte totals remain null while the selected membership is unresolved. Use `summary.intended_scope_resolved` to distinguish intended totals from observed values. Read `summary.assessed` for the counts and scope of the portion mona could assess. Its `scope` is `snapshot`, `pending`, or `none`. `available_inputs`, `missing_inputs`, and `released_inputs` report distinct categories.
- `verify --details` returns `logical_input_id`, `path`, `availability`, `verification`, `expected`, `measured`, and `available` for each input. `expected` and `measured` have sizes and SHA-256 digests when available. `measured` is null when the file could not be measured. `available` lists verified alternate copies by path and storage tier.
- `publish` reports `proposed_rebinding_source_count`, `verified_rebinding_source_count`, and `verification_scope`. The scope is `none` when no rebindings were verified, `rebindings` when at least one was verified with no full coverage, or `full_output` when the checked rebindings cover all output inputs. Use a separate `verify-public` result for independent anonymous restoration.

## Save and page through a complete result

```sh
mona search "reads:$study_accession" --limit 10 --save-report search-report.json --json
mona report search-report.json --section diagnostics --limit 20 --json
```

Read `details.next_cursor` and pass it as `--cursor` with the same file and section for the next page. Use `--section changes` for the full before-and-after difference rows or `--section details` for the operation's item rows. The report query exits successfully when it reads the requested page. Inspect `summary.reported_status` and `summary.reported_exit_code` for the original operation. Saved reports retain that operation's full top-level diagnostics and delta and include `summary.report_complete`. A report cursor identifies its saved contents and section, so reading later pages never repeats acquisition, compares against a different workspace, or writes project state.

The default inline preview includes at most 50 diagnostics and 50 change rows. Use `--cursor` only for read-only commands or previews. For a mutation, save the report in the first invocation. `--save-report` and `--cursor` cannot be combined. Add `--save-report` to the original invocation when you need to retrieve every row without repeating work. Use an unused report filename outside project metadata paths. Existing files, symlinks, and names ending in `.mona.json` are rejected. Reports can include local paths and study metadata. Keep the file under the same access policy as the inputs. If saving fails after the operation runs, `summary.report_saved` is false and a diagnostic identifies the save failure.

## Exit status

| Exit code | Status | Interpretation |
| --- | --- | --- |
| 0 | `success` | The requested operation succeeded. A plan or metadata query can succeed with unresolved bytes or incomplete workspace. |
| 1 | `failed` | An error prevented the requested outcome. Inspect diagnostics and any per-input changes. |
| 2 | `failed` | Invalid command arguments or an invalid value reported as `invalid_argument`. |
| 3 | `partial` | Part of the scope completed. Inspect pinned and remaining inputs before retrying. |
| 4 | `unresolved` | Adoption, acquisition, or validation is still incomplete. For example, `resolve` can write the adopted target set and return 4. |
| 5 | `unknown` | The available evidence could not establish an outcome. |
| 130 | `failed` | The invocation was interrupted by SIGINT. The JSON result reports `interrupted`. Inspect the Pending record, Workspace, or current Snapshot before resuming. |

## Error identifiers

| Area | Identifiers |
| --- | --- |
| Arguments and definitions | `invalid_argument`, `invalid_intent`, `invalid_snapshot`, `unsupported_schema`, `unsupported_provider`, `identity_mismatch`, `invalid_path`, `invalid_binding`, `invalid_selection`, `target_not_found` |
| Sources and resolution | `source_unavailable`, `source_ambiguous`, `source_changed`, `source_unverified`, `resolution_incomplete`, `unpinned_input`, `content_missing`, `content_mismatch`, `content_change_requires_approval`, `local_content_required` |
| Workspace and privacy | `path_conflict`, `ownership_unknown`, `last_known_copy`, `privacy_restriction`, `cache_corrupt`, `pool_untrusted` |
| Transfer and policy | `offline`, `download_disabled`, `copy_disabled`, `budget_exceeded`, `unknown_size`, `transfer_failed`, `transfer_interrupted`, `transfer_representation_changed`, `interrupted` |
| Approvals and recovery | `approval_required`, `approval_mismatch`, `project_changed`, `transaction_conflict`, `recovery_required`, `pending_missing`, `pending_conflict` |
| Sharing and operation failures | `import_conflict`, `import_base_missing`, `public_restore_failed`, `permission_denied`, `io_error`, `internal_error` |

## Normalized analysis listing

`mona list --output DIRECTORY` writes `normalized.json` (`mona.normalized-listing/1`) and TSV tables. Use `definition` for IDs and completeness, `inputs` for placement, digests, roles, and availability, and `sources`, `source_metadata`, `source_checksums`, and `source_geo_origins` for archive provenance. Read roles in `inputs` express analysis semantics. Source observations and their evidence basis appear in `source_metadata`. Each `source_geo_origins` row gives the accession type (`GSM` or `GSE`) and accession for a recorded origin. The selected or established GEO accessions remain in `source_metadata`.

`requests` and `request_membership` record adopted membership. `selections` and `selection_membership` contain user grouping. `bindings` and `binding_edges` provide relationship types, roles, child IDs and positions. `diagnostics` records listing issues. Join foreign keys by Logical Input and Binding IDs. Source tables also use `source_index` per Logical Input. Important nullable fields carry one of four states, `known`, `unknown`, `not_applicable`, or `not_acquired`. Use `project_relative_path` under the verified target directory. Treat `actual_path` as environment-specific.

## Public verification report

The CLI summary reports `failed_input_count` and `unresolved_input_count`. Request detail rows or an output file for affected input IDs. `verify-public --output PATH` writes `mona.public-verification/1` with the checked Snapshot and Dataset IDs, product version, execution time, scope, received bytes, overall `publicly_restored` (true, false, or null), failed and unresolved input IDs, and source/content results and diagnostics. Treat per-Source availability separately from Content-level success. A verified Source can establish public recovery of the pinned bytes even when another location fails.
