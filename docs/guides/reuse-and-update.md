# Reuse, update, and compare definitions

## Reuse part of another project

Import copies the selected definitions by value. The importing study can carry on independently once it has the required bytes, even if the original repository later moves.

```sh
mona init new-study
mona --project new-study import previous.mona.json --selection pilot --prefix shared
mona --project new-study import previous.mona.json --selection pilot --prefix shared --apply
mona --project new-study plan --offline
mona --project new-study sync --offline
```

Import previews and checks destination paths without downloading input bodies. An existing matching regular file can be reused. A mismatching file, symlink, or non-directory parent raises a placement conflict before adoption. `--prefix` lets you choose another relative destination. The checked placement is revalidated during apply.

The last command succeeds offline when exact bytes are already accessible. For local-only Sources, arrange access separately. You can give a local project directory instead of a Snapshot filename. mona reads its `inputs.mona.json`. Pass `--expected-snapshot-id ID` when you have the expected ID for a directory, file, or Git import. Scope by `--input`, `--path`, `--run`, `--sample`, or `--reference-set` where appropriate. Catalog entries are another source of definitions.

```sh
mona catalog list
mona catalog show tutorial
mona catalog snapshot tutorial tutorial.mona.json
```

These catalog commands access definitions and leave fetching to `restore` or `sync`.

## Import from Git and compare upstream changes

Use `mona import REPOSITORY --git REF --git-path PATH --apply` to read a Snapshot file from a local Git repository or a supported public HTTPS Git server. Use a full commit ID for scripted reuse. mona records the resolved commit and scoped comparison base. Remote use requires a server that supports Git protocol v2 with filtered fetch and a Snapshot that fits transport limits. A shared Snapshot file remains the simplest option when the server lacks those features.

Review an upstream revision against the original import and your local copy. The comparison can resolve a path or Selection from either definition. If multiple import bases exist, pass the base Snapshot ID with `--compare`.

```sh
mona --project new-study import compare updated.mona.json --path shared/input.bin --details
mona --project new-study import compare updated.mona.json --path shared/input.bin \
  --take-upstream "$change_key" --apply
```

Set `change_key` to the displayed key for the change you reviewed, such as an input ID followed by `#content`. Repeat `--take-upstream KEY` or `--keep-local KEY` to choose sides for reported in-scope fields. An empty Selection produces no changes. If a Binding update affects more inputs, include every affected input in the scope before applying it. The comparison preview leaves Intent and Snapshot unchanged.

## Update reference data and preserve the previous analysis

After acquiring the [GENCODE example](reference-data.md), first save a named definition for the older reference. Edit the `genome` and `annotation` request declarations for the new release, keeping the request keys. For GENCODE 47, select `gencode.v47.annotation.gtf.gz` for the annotation and the applicable GRCh38 primary assembly FASTA for the genome. Review the update before authorizing replacement bytes.

```sh
mona snapshot create before.mona.json --reference-set reference
# Edit the two release selectors and the annotation member in mona.toml.
mona plan --operation update --reference-set reference --target revised-ref --details
mona update --reference-set reference --target revised-ref \
  --allow-content-change --max-download-bytes "$approved_bytes"
mona snapshot create after.mona.json --reference-set reference
mona snapshot compare before.mona.json after.mona.json --details
```

Keep the two saved Snapshots in Git and materialize each in a separate directory to reproduce its analysis. For archive drift, `mona upstream` reports changes or unknown observations without adopting them. A regular `sync` retains adopted membership. Use `update` and explicit Content-change authorization when the change is intentional. Edit only `placement` or `output` if you want to change the layout of the already adopted set without refreshing membership.

## Rebind a Source while keeping the pinned bytes

Edit the existing request to point to the new Source, keeping the request key. If one unmatched member remains, use `mona update --rebind "$logical_id"`. If several members remain, provide each exact correspondence with `--rebind-member "$logical_id=$new_member"`. Use `ACCESSION#MEMBER` on the right when the member path exists under more than one accession. Review the same correspondence with `mona plan --operation update` before applying it. mona independently acquires the replacement and checks it against the old pin, so use a transfer cap appropriate for that file.
