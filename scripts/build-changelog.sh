#!/usr/bin/env bash
set -euo pipefail

# Run from the repository root before building the documentation.
page=docs/project/changelog.md
tmp=$(mktemp "$page.XXXXXX")
trap 'rm -f "$tmp"' EXIT

printf '# Changelog\n\n' > "$tmp"
gh api --paginate 'repos/K81ta/mona/releases?per_page=100' |
  jq -sr 'add | map(select(.draft == false)) | sort_by(.published_at) | reverse | .[] |
        "## " + .tag_name + " · " + .published_at[:10] + "\n\n" +
        (.body // "") + "\n\n[View release on GitHub](" + .html_url + ")\n"' >> "$tmp"
mv "$tmp" "$page"
