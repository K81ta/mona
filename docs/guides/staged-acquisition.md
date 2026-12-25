# Acquire a pilot subset and resume elsewhere

Set `study_accession` to your public study's accession. Choose a study and read distribution whose metadata reports the files you intend to acquire.

```sh
mona init study
cd study
mona add "reads:$study_accession" --key cohort --placement reads
mona plan --details
mona resolve
mona pending --details
```

Choose the pilot Runs from the adopted metadata. `resolve` records the target membership in `mona.pending.json`. It can finish with exit code 4 (`unresolved`) while the body bytes still need pinning. An initial scoped `sync` can also establish the adopted target.

```sh
mona sync --run "$pilot_run" --max-download-bytes "$pilot_cap"
mona snapshot create pilot.mona.json --run "$pilot_run"
```

A scoped acquisition may exit 3 (`partial`) after pinning the requested files. Use the JSON status, diagnostics, and actual pins to decide whether to create a fully pinned pilot Snapshot.

Transfer `mona.toml`, `mona.pending.json`, and the base `inputs.mona.json` if one existed when you adopted the target. Also transfer the pilot bytes or arrange cache, pool, or registered access to them. Use filenames and relative placement expected by the receiving project.

```sh
mona --project second-environment pending --details
mona --project second-environment plan --operation resume
mona --project second-environment resume --max-download-bytes "$remaining_cap"
```

The final acquisition promotes the Pending record to `inputs.mona.json`. Any sizes recorded at adoption are checked against the sources or bytes delivered during resume. If a known size no longer matches, inspect the archive and retain the original record until you have chosen how to proceed. Both `resume` and `plan --operation resume` require the Pending record. During a Pending acquisition, keep both checked records together. Editing adopted membership midway or replacing a missing record with a new enumeration may change the study, so inspect `mona pending` and follow the [recovery guide](troubleshooting.md) if they disagree. Use `mona upstream` and a separately reviewed update to adopt a revised cohort.
