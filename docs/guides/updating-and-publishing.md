# Publish and independently verify data

Use a saved analysis Snapshot. Deposit the files through an archive you are authorized to use. mona checks archive content and writes a shareable definition. The deposit itself happens outside mona.

For a file with a stable project-relative path, use the Logical Input ID from `mona list analysis.mona.json --table inputs --json`. Set `input_id` to that ID and `public_url` to its anonymous public endpoint. For repository-specific coordinates, supply a serialized Source object in the same `INPUT=SOURCE` argument.

```sh
mona publish analysis.mona.json --rebind "$input_id=$public_url" \
  --max-download-bytes "$approved_bytes" --dry-run
mona publish analysis.mona.json --rebind "$input_id=$public_url" \
  --max-download-bytes "$approved_bytes" --output paper.mona.json --apply
mona verify-public paper.mona.json --dry-run --max-download-bytes "$approved_bytes"
mona verify-public paper.mona.json --max-download-bytes "$approved_bytes" \
  --output public-verification.json
```

Use the preview to inspect the proposal. `publish --apply` verifies the rebindings you supplied. A redaction-only publication can succeed offline with `verification_scope: "none"`. It can still contain local Sources. `rebindings` means at least one Source was verified and the result has no full-output coverage. `full_output` reports that every output input had its rebound Sources verified. Review the proposed and verified Source counts. Use `verify-public` for an independent test of the intended public scope. A rebind compares the selected public Sources to existing pins. A byte-identical rebinding keeps the Dataset ID and changes the Snapshot ID. If an archive recompressed the data, the different bytes require a separate Content revision and review of the resulting definition.

Independent verification fetches fresh bytes without project-local data, registered files, pools, the private cache, or credentials. A cached, successful offline `verify` establishes local integrity only. Review individual results and the report before circulating the Snapshot. Publish a successful report with the exact Snapshot tested where appropriate, and retain the original private definition and data separately. An empty verification scope fails with `invalid_selection`. An actual zero-byte public file still requires an independent retrieval and digest check. Access and authorization can change, so describe the report as evidence of the verification run.

Review the Snapshot for sample codes, private descriptive material, and study metadata before making it public. `publish --redact FIELD` supports explicit portable metadata removal. If a placement path reveals private information, preview `--redact inputs.path`, then review the changed paths before sharing. Publication omits internal request layout evidence. Explicit redactions can also cover request keys, selections, imports, descriptive fields, Binding labels, and Source metadata. Review the exported file for remaining paths, identifiers, and labels.
