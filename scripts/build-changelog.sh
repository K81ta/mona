#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
page=docs/project/changelog.md
tmp=$(mktemp "$page.XXXXXX")
trap 'rm -f "$tmp"' EXIT
{
  printf '# Changelog\n\n'
  for note in docs/project/release-notes-*.md; do
    test -f "$note"
    title=$(sed -n '1s/^# //p' "$note")
    test -n "$title"
    printf -- '- [%s](%s)\n' "$title" "${note##*/}"
  done
  printf '\nFor previously published versions, see [GitHub releases](https://github.com/K81ta/mona/releases).\n'
} > "$tmp"
if [[ ${1:-} == --check ]]; then
  diff -u "$page" "$tmp"
else
  if ! cmp -s "$page" "$tmp"; then
    cat "$tmp" > "$page"
  fi
fi
