#!/usr/bin/env sh
set -eu
SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
PY=""
if [ -n "${SULDE_KB_HOME:-}" ] && [ -x "${SULDE_KB_HOME}/venv/bin/python" ]; then
  PY="${SULDE_KB_HOME}/venv/bin/python"
elif [ -x "${HOME}/.sulde/data/kb/venv/bin/python" ]; then
  PY="${HOME}/.sulde/data/kb/venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
  PY="$(command -v python3)"
else
  PY="python"
fi
export PYTHONDONTWRITEBYTECODE=1
export PYTHONUTF8=1
export PYTHONIOENCODING=utf-8
export SULDE_HOST_PROVIDER=agy
exec "$PY" -B "$SCRIPT_DIR/run-hook.py" "$@"
