#!/usr/bin/env bash
# sulde-cc — git pre-commit hook: advise on branch naming pattern.
#
# Default pattern: ^dev/[^/]+/.+$  (e.g. dev/alice/feat-login)
# Override via .sulde-config.yaml: enforcement.branch.pattern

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

pattern_default="^dev/[^/]+/.+$"
pattern=""
if [ -n "$config" ]; then
  pattern=$(sed -n 's/^[[:space:]]*pattern:[[:space:]]*//p' "$config" \
            | head -1 | tr -d '"' | tr -d "'")
fi
[ -z "$pattern" ] && pattern="$pattern_default"

current="$(git symbolic-ref --short HEAD 2>/dev/null || echo "")"
[ -z "$current" ] && exit 0

# Allow protected branches themselves to skip the format check; the
# branch-protect hook reports direct commits separately.
case "$current" in
  main|develop|master) exit 0 ;;
esac

if ! echo "$current" | grep -Eq "$pattern"; then
  cat >&2 <<EOF
⚠️  sulde-cc advice: branch name '$current' does not match configured pattern.
   pattern: $pattern
   suggested: dev/<alias>/<slug>   (e.g. dev/alice/feat-login)

Rename: git branch -m <new-name>
Advice only; Sulde allows the commit at every diagnostic level.
EOF
  exit 0
fi

exit 0
