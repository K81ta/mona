#!/usr/bin/env bash
set -euo pipefail

# Build the release page for the version documented on this site.
tag=v0.4.0
page=docs/project/changelog.md
release=$(gh api "repos/K81ta/mona/releases/tags/$tag")
published=$(jq -er --arg tag "$tag" 'select(.tag_name == $tag and .draft == false) | .published_at[:10]' <<< "$release")
release_url=$(jq -er '.html_url' <<< "$release")

tmp=$(mktemp "$page.XXXXXX")
trap 'rm -f "$tmp"' EXIT
{
  printf '# Read the %s release notes\n\n' "$tag"
  printf 'Published %s. [Open the GitHub release](%s)\n\n' "$published" "$release_url"
  cat <<'MARKDOWN'
## Use the changes in your analysis

- [Declare an expected MD5 or SHA-256 for a URL](../guides/local-and-urls.md#direct-url).
- [Register several local files under one name](../guides/local-and-urls.md#local-fastq).
- [Refresh a previously locked input](../guides/update-inputs.md#refresh-an-input).

MARKDOWN
  jq -r '(.body // "") | sub("^## What.s Changed\r?\n"; "## Read the published changes\n\n")' <<< "$release"
} > "$tmp"
mv "$tmp" "$page"
