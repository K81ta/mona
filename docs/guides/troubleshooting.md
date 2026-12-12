# Troubleshoot acquisition and restoration

| Symptom | What to do |
| --- | --- |
| An archive returns a partial or unknown result | Use `mona search SOURCE --details` or `mona upstream --details`. Look for an ambiguous distribution, unavailable member, or omitted size. Keep a previously adopted Snapshot while resolving evidence. |
| The transfer or space estimate is unknown | Inspect the per-input plan. Prefer a Source with authoritative size and digest. Where acceptable, run with an explicit `--max-download-bytes` and `--allow-unknown-size`. Allow space for temporary bytes and filesystem overhead. |
| A placed file is modified or a new path is occupied | Run offline `verify`. Use a fresh target for an occupied path. Use `verify --details` to get the expected and measured bytes for a modified file, then [repair with a backup](restoring-and-verifying.md#repair-a-placed-file-that-has-changed). For a manual move, use scoped `rediscover`. |
| A transfer was interrupted | Inspect `mona pending` and the diagnostics. Run `resume` when there is a Pending record, or repeat the explicit restore. Budget for a full transfer when the stored partial cannot be validated. |
| The Pending record is absent or disagrees with Intent | Recover the matching `mona.toml`, `mona.pending.json`, and base Snapshot from the same saved state. Keep the conflicting files separately. Adopting a different target is a new research decision. |
| Workspace metadata was lost | Use `mona rebuild SNAPSHOT --target DIRECTORY --verify` to re-measure placements. For files moved elsewhere, use `rediscover`. Rebuilt evidence cannot establish earlier ownership. |
| A transaction reports `recovery_required` or `transaction_conflict` | Stop concurrent writers, keep `.mona/` and the project files, and restore access or available space. Retry the operation once the conflict clears. Preserve and report the diagnostic if recovery fails. |
| A cached object or pool file fails verification | Start with `cache verify` or `pool verify NAME`. Have the pool administrator restore the correct file and rebuild the index. For a private cache, retain a verified independent copy and use the [cache removal preview](storage.md). |
| An expected Snapshot ID differs | Obtain the intended definition from the sender and compare the ID through the trusted channel before retrying. |
| A file was released or source privacy blocks a share | Explicitly restore the released input when ready. For unpublished data, provide files through a trusted channel or use a verified public rebind after deposition. |
| Public verification fails despite local success | Inspect the per-input report. Try the precise accessible public distribution. Local copies, credentials, and transient signed links cannot establish anonymous public availability. |

For automation, read the [structured status and diagnostics](../reference/json.md). For command syntax, run `mona help COMMAND`.
