#!/usr/bin/env bash
# sulde-cc pre-commit hook installer (Android frontend).
#
# Installs a `.git/hooks/pre-commit` that sources the Sulde advisory checks from
# the plugin install. Idempotent — safe to re-run.
#
# Requires:
#   - bash (Windows: use Git Bash or WSL2)
#   - CLAUDE_PLUGIN_ROOT environment var, OR auto-detection of plugin path

set -eu

FRONTEND_ROOT="$(cd "$(dirname "$0")/.." && pwd)"

if [ -z "${CLAUDE_PLUGIN_ROOT:-}" ] && [ -n "${PLUGIN_ROOT:-}" ]; then
  if [ -d "$PLUGIN_ROOT/runtime/hooks/git-precommit" ]; then
    CLAUDE_PLUGIN_ROOT="$PLUGIN_ROOT/runtime"
  elif [ -d "$PLUGIN_ROOT/hooks/git-precommit" ]; then
    CLAUDE_PLUGIN_ROOT="$PLUGIN_ROOT"
  fi
fi

if [ -z "${CLAUDE_PLUGIN_ROOT:-}" ]; then
  # Try the typical user-scope install locations (Claude Code, then Antigravity).
  if [ -d "$HOME/.claude/plugins/cache" ]; then
    plugin_path="$(find "$HOME/.claude/plugins/cache" -maxdepth 3 -name "sulde-cc" -type d 2>/dev/null | head -1)"
    if [ -n "$plugin_path" ]; then
      CLAUDE_PLUGIN_ROOT="$(dirname "$plugin_path")/sulde-cc/$(ls -t "$(dirname "$plugin_path")/sulde-cc/" 2>/dev/null | head -1)"
    fi
  elif [ -d "$HOME/.gemini/config/plugins/sulde/runtime/hooks/git-precommit" ]; then
    CLAUDE_PLUGIN_ROOT="$HOME/.gemini/config/plugins/sulde/runtime"
  fi
fi

if [ -z "${CLAUDE_PLUGIN_ROOT:-}" ] || [ ! -d "$CLAUDE_PLUGIN_ROOT" ]; then
  cat >&2 <<EOF
❌ CLAUDE_PLUGIN_ROOT not set and auto-detection failed.

Set it manually:
  export CLAUDE_PLUGIN_ROOT=/path/to/sulde-cc/plugin
  bash $0

Or pass it inline:
  CLAUDE_PLUGIN_ROOT=/path/to/sulde-cc bash $0
EOF
  exit 1
fi

GIT_DIR="$(git -C "$FRONTEND_ROOT" rev-parse --absolute-git-dir 2>/dev/null || echo "")"
if [ -z "$GIT_DIR" ]; then
  echo "❌ '$FRONTEND_ROOT' is not a git repository. Run 'git init' first." >&2
  exit 1
fi

# OS detect — emit Windows CRLF reminder if running under msys/cygwin (Git Bash).
case "${OSTYPE:-}" in
  msys*|cygwin*)
    cat <<EOF
⚠️  Windows detected. Ensure .git/hooks/pre-commit uses LF (not CRLF):
   git config core.autocrlf input
EOF
    ;;
esac

HOOKS_SRC="$CLAUDE_PLUGIN_ROOT/hooks/git-precommit"
HOOK_DST="$GIT_DIR/hooks/pre-commit"

mkdir -p "$GIT_DIR/hooks"
if [ -e "$HOOK_DST" ] && ! head -5 "$HOOK_DST" | grep -q "sulde-cc pre-commit hook"; then
  echo "Existing non-Sulde pre-commit hook retained at $HOOK_DST; integrate the advisory runner manually." >&2
  exit 0
fi
cat > "$HOOK_DST" <<EOF
#!/usr/bin/env bash
# sulde-cc pre-commit hook (installed $(date -u '+%Y-%m-%dT%H:%M:%SZ') by $0)
# Sulde diagnostics are bounded and advisory; host/repository permissions remain unchanged.

PLUGIN_HOOKS="$HOOKS_SRC"

if [ ! -d "\$PLUGIN_HOOKS" ]; then
  echo "⚠️  sulde-cc plugin hooks not found at \$PLUGIN_HOOKS" >&2
  echo "    (commit allowed — install sulde-cc plugin to restore advisory checks)" >&2
  exit 0
fi

if command -v python3 >/dev/null 2>&1; then
  python3 -B "\$PLUGIN_HOOKS/advisory_runner.py" || echo "sulde advice unavailable; commit continues" >&2
else
  echo "sulde advice unavailable: python3 missing; commit continues" >&2
fi
exit 0
EOF

chmod +x "$HOOK_DST"

echo "✅ sulde-cc pre-commit hook installed at: $HOOK_DST"
echo "   Plugin hooks dir: $HOOKS_SRC"
echo ""
echo "   Test with a dry commit:"
echo "     touch tmp.txt && git add tmp.txt && git commit -m 'test'  # Sulde reports findings without rejecting the commit"
