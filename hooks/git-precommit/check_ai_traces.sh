#!/usr/bin/env bash
# sulde-cc — advisory publication checks (legacy filename/config retained).
#
# Two layers:
#   1. configured paths — potentially private or local state to review
#      (.claude/, CLAUDE.md, .ai-workspace/, .sulde-grace-*, .sulde-config.yaml)
#   2. optional keywords — publication clues, not authorship or quality findings.
#
# Both lists overridable via .sulde-config.yaml: enforcement.ai_traces.

set -u
# Diagnostic failures must never veto a Git operation.
trap 'exit 0' EXIT

config=""
dir="$(pwd)"
while [ "$dir" != "/" ]; do
  if [ -f "$dir/.sulde-config.yaml" ]; then
    config="$dir/.sulde-config.yaml"
    break
  fi
  dir="$(dirname "$dir")"
done

# Defaults (kept conservative — paths only; keywords disabled by default
# because diff scanning can have false positives).
default_paths=".claude/ CLAUDE.md .ai-workspace/ .sulde-config.yaml .sulde-grace-started .sulde-grace-ended"

paths_cfg=""
keywords_cfg=""
if [ -n "$config" ]; then
  paths_cfg=$(sed -n 's/.*forbidden_paths:[[:space:]]*\[\([^]]*\)\].*/\1/p' "$config" \
              | head -1 | tr -d '"' | tr "'" ' ' | tr ',' ' ' | tr -s ' ')
  keywords_cfg=$(sed -n 's/.*forbidden_keywords:[[:space:]]*\[\([^]]*\)\].*/\1/p' "$config" \
                 | head -1 | tr -d '"' | tr "'" ' ' | tr ',' ' ' | tr -s ' ')
fi
paths="${paths_cfg:-$default_paths}"

staged="$(git diff --cached --name-only 2>/dev/null)"
[ -z "$staged" ] && exit 0

violations=""
for p in $paths; do
  [ -z "$p" ] && continue
  # Trailing slash means dir; match `path/` prefix. No trailing slash:
  # match exact name OR as dir prefix.
  if echo "$staged" | grep -Eq "(^|/)${p%/}(/|$)"; then
    violations="${violations}${violations:+, }$p"
  fi
done

if [ -n "$violations" ]; then
  cat >&2 <<EOF
⚠️  sulde-cc publication advice: staged paths match local-state configuration.
   configured paths matched: $violations

Review intended publication against this project's policy. A match is not proof
of a leak or poor code quality. No files or index entries were changed.
EOF
  exit 0
fi

# Optional keyword scan over staged diff.
if [ -n "$keywords_cfg" ]; then
  diff_added="$(git diff --cached --no-color --unified=0 | grep -E '^\+' | grep -Ev '^\+\+\+')"
  for kw in $keywords_cfg; do
    [ -z "$kw" ] && continue
    if echo "$diff_added" | grep -Fqi "$kw"; then
      cat >&2 <<EOF
⚠️  sulde-cc publication advice: configured keyword '$kw' found in staged diff.

Check its context; legitimate API names, licenses and generated provenance should
be retained. This diagnostic does not veto the operation or request automatic removal.
EOF
      exit 0
    fi
  done
fi

exit 0
