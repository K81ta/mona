#!/usr/bin/env bash
set -euo pipefail

page=docs/project/changelog.md
tmp=$(mktemp "$page.XXXXXX")
trap 'rm -f "$tmp"' EXIT
{
  printf '# Changelog\n\n<ul>\n'
  gh api --paginate 'repos/K81ta/mona/pulls?state=closed&base=main&per_page=100' |
    jq -sr '
      add | map(select(.merged_at != null)) | unique_by(.number)
      | sort_by(.merged_at, .number) | reverse[]
      | "<li><a href=\"\(.html_url | @html)\">#\(.number) \(.title | @html)</a></li>"
    '
  printf '</ul>\n'
} > "$tmp"
mv "$tmp" "$page"
