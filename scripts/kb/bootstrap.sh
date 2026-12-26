#!/usr/bin/env bash
# Bootstrap the stable, version-independent Sulde KB runtime home.

set -u

# Runtime trees are generation-sealed.  Bootstrap and every Python child it
# launches must not mutate them by materializing import caches.
PYTHONDONTWRITEBYTECODE=1
export PYTHONDONTWRITEBYTECODE

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
SULDE_ROOT=${SULDE_HOME:-"$HOME/.sulde"}
KB_HOME=${SULDE_KB_HOME:-"$SULDE_ROOT/data/kb"}
if [ -n "${SULDE_LAUNCHER_HOME:-}" ]; then
  LAUNCHER_HOME=$SULDE_LAUNCHER_HOME
elif [ "$KB_HOME" = "$SULDE_ROOT/data/kb" ]; then
  LAUNCHER_HOME=$SULDE_ROOT
else
  # Explicit portable/test homes remain self-contained.
  LAUNCHER_HOME=$KB_HOME
fi
resolve_venv_python() {
  if [ -x "$KB_HOME/venv/bin/python" ]; then
    printf '%s\n' "$KB_HOME/venv/bin/python"
  elif [ -x "$KB_HOME/venv/Scripts/python.exe" ]; then
    printf '%s\n' "$KB_HOME/venv/Scripts/python.exe"
  else
    return 1
  fi
}
to_native_path() {
  if command -v cygpath >/dev/null 2>&1; then
    cygpath -w "$1"
  elif [ -d "$1" ]; then
    (CDPATH= cd -- "$1" && { pwd -W 2>/dev/null || pwd; })
  else
    printf '%s\n' "$1"
  fi
}
VENV_PYTHON=""  # 由 resolve_venv_python 在 venv 创建后解析
DRY_RUN=false
LAUNCHERS_ONLY=false
REPAIR_GENERATED_BYTECODE=false
HOST_PROVIDER=${SULDE_HOST_PROVIDER:-auto}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --help|-h)
      if [ "$#" -eq 1 ]; then
        echo "usage: bootstrap.sh [--dry-run] [--launchers-only] [--repair-generated-bytecode] [--host claude|codex|agy|auto]"
        exit 0
      fi
      exit 2 ;;
    --dry-run) DRY_RUN=true ;;
    --launchers-only) LAUNCHERS_ONLY=true ;;
    --repair-generated-bytecode) REPAIR_GENERATED_BYTECODE=true ;;
    --host)
      [ -n "${2:-}" ] || { echo "bootstrap failed: --host needs a value" >&2; exit 2; }
      HOST_PROVIDER=$2
      shift
      ;;
    --host=*) HOST_PROVIDER=${1#*=} ;;
    *)
      echo "usage: bootstrap.sh [--dry-run] [--launchers-only] [--repair-generated-bytecode] [--host claude|codex|agy|auto]" >&2
      exit 2
      ;;
  esac
  shift
done

if [ "$REPAIR_GENERATED_BYTECODE" = true ] && [ "$LAUNCHERS_ONLY" != true ]; then
  echo "bootstrap failed: --repair-generated-bytecode requires --launchers-only" >&2
  exit 2
fi

case "$HOST_PROVIDER" in
  claude|codex|agy) ;;
  auto)
    case "$SCRIPT_DIR" in
      */.codex/*) HOST_PROVIDER=codex ;;
      */.claude/*) HOST_PROVIDER=claude ;;
      */.gemini/*) HOST_PROVIDER=agy ;;
      *)
        if [ -n "${CODEX_THREAD_ID:-}${CODEX_CI:-}" ] && [ -z "${CLAUDECODE:-}${CLAUDE_CODE_ENTRYPOINT:-}${CLAUDE_SESSION_ID:-}${ANTIGRAVITY_AGENT:-}${ANTIGRAVITY_CONVERSATION_ID:-}" ]; then
          HOST_PROVIDER=codex
        elif [ -n "${CLAUDECODE:-}${CLAUDE_CODE_ENTRYPOINT:-}${CLAUDE_SESSION_ID:-}" ] && [ -z "${CODEX_THREAD_ID:-}${CODEX_CI:-}${ANTIGRAVITY_AGENT:-}${ANTIGRAVITY_CONVERSATION_ID:-}" ]; then
          HOST_PROVIDER=claude
        elif [ -n "${ANTIGRAVITY_AGENT:-}${ANTIGRAVITY_CONVERSATION_ID:-}" ] && [ -z "${CODEX_THREAD_ID:-}${CODEX_CI:-}${CLAUDECODE:-}${CLAUDE_CODE_ENTRYPOINT:-}${CLAUDE_SESSION_ID:-}" ]; then
          HOST_PROVIDER=agy
        elif command -v claude >/dev/null 2>&1 && ! command -v codex >/dev/null 2>&1 && ! command -v agy >/dev/null 2>&1; then
          HOST_PROVIDER=claude
        elif command -v codex >/dev/null 2>&1 && ! command -v claude >/dev/null 2>&1 && ! command -v agy >/dev/null 2>&1; then
          HOST_PROVIDER=codex
        elif command -v agy >/dev/null 2>&1 && ! command -v claude >/dev/null 2>&1 && ! command -v codex >/dev/null 2>&1; then
          HOST_PROVIDER=agy
        else
          echo "bootstrap failed: auto host is ambiguous; pass --host claude, --host codex, or --host agy" >&2
          exit 2
        fi
        ;;
    esac
    ;;
  *)
    echo "bootstrap failed: host must be claude, codex, agy, or auto" >&2
    exit 2
    ;;
esac

if [ "$DRY_RUN" = true ]; then
  if [ "$LAUNCHERS_ONLY" = true ]; then
    cat <<EOF
Sulde launcher refresh plan
KB home: $KB_HOME
Host provider: $HOST_PROVIDER
1. Regenerate host-neutral launchers under $LAUNCHER_HOME/bin
2. Record launcher spec, entrypoint, runtime and generated-file digests
3. Verify every launcher resolves the current runtime before reporting ready
4. Preserve a scheduler seal only when deployment, owner, generation and runner bytes all still match
5. If requested, remove generated Python bytecode only after the remaining staged tree matches its sealed generation
No venv, package, model, index, memory, host-settings or plugin-registry write executed in dry-run mode.
EOF
    exit 0
  fi
  cat <<EOF
Sulde KB bootstrap plan
KB home: $KB_HOME
Host provider: $HOST_PROVIDER
1. Create stable data directory: $KB_HOME
2. Create venv if missing: python3 -m venv $KB_HOME/venv
3. Install missing packages into venv: fastembed jieba cryptography pyyaml
4. Verify or preload models into $KB_HOME/fastembed_cache (HF_ENDPOINT is preserved):
   BAAI/bge-small-zh-v1.5 and BAAI/bge-reranker-base
5. Build first index if missing: SULDE_KB_HOME=$KB_HOME scripts/kb/kb-index build
6. Create session memory database if missing: SULDE_KB_HOME=$KB_HOME scripts/kb/kb-index mem-init
7. Create host-neutral stable launchers for Claude Code and Codex caches
8. Merge Sulde statusLine into Claude Code settings and check the configured command only when --host claude is selected
No pip install, model download, index build, launcher, or host settings write executed in dry-run mode.
EOF
  exit 0
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "bootstrap failed: python3 is required; install Python 3.10+ and retry." >&2
  exit 1
fi

SOURCE_ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/../.." && { pwd -W 2>/dev/null || pwd; })
if [ "$LAUNCHERS_ONLY" = true ]; then
  mkdir -p "$KB_HOME"
  if [ "$REPAIR_GENERATED_BYTECODE" = true ]; then
    if ! python3 "$SCRIPT_DIR/launcher_contract.py" repair-bytecode \
      --source-root "$SOURCE_ROOT"
    then
      echo "bootstrap failed: runtime contains drift beyond generated bytecode." >&2
      exit 1
    fi
  fi
  # Positional arguments also support macOS Bash 3.2 with nounset enabled;
  # expanding an empty array there raises an unbound-variable error.
  set -- python3 "$SCRIPT_DIR/launcher_contract.py" install \
    --home "$LAUNCHER_HOME" --data-home "$KB_HOME" --interpreter-home "$KB_HOME" \
    --source-root "$SOURCE_ROOT"
  if [ "$HOST_PROVIDER" = codex ]; then
    set -- "$@" --require-scheduler-seal
  fi
  if ! "$@"
  then
    echo "bootstrap failed: stable launcher refresh did not verify." >&2
    exit 1
  fi
  LAUNCHERS_STATUSLINE_NOTE=""
  if [ "$HOST_PROVIDER" = claude ] && LAUNCHERS_VENV_PYTHON=$(resolve_venv_python); then
    WIN_SCRIPT_DIR=$(to_native_path "$SCRIPT_DIR")
    WIN_KB_HOME=$(to_native_path "$KB_HOME")
    WIN_CONFIGURATOR="$WIN_SCRIPT_DIR/configure-statusline.py"
    INSPECT_JSON=$("$LAUNCHERS_VENV_PYTHON" "$WIN_CONFIGURATOR" --inspect --json --observer-isolated --kb-home "$WIN_KB_HOME" 2>/dev/null || true)
    STATUSLINE_STATE=$(printf '%s' "$INSPECT_JSON" | "$LAUNCHERS_VENV_PYTHON" -c 'import json,sys
try:
    data = json.loads(sys.stdin.read() or "{}")
    print(data.get("status", "") if isinstance(data, dict) else "")
except ValueError:
    print("")
' 2>/dev/null || true)
    if [ "$STATUSLINE_STATE" = "stale_sulde_path" ]; then
      if "$LAUNCHERS_VENV_PYTHON" "$WIN_CONFIGURATOR" --install --kb-home "$WIN_KB_HOME"; then
        if "$LAUNCHERS_VENV_PYTHON" "$WIN_CONFIGURATOR" --check --kb-home "$WIN_KB_HOME"; then
          LAUNCHERS_STATUSLINE_NOTE="已迁移至当前稳定启动器"
        else
          LAUNCHERS_STATUSLINE_NOTE="statusLine 已更新但自检未通过，已保留修改前备份"
          echo "warning: statusLine 已更新但自检未通过，已保留修改前备份" >&2
        fi
      else
        LAUNCHERS_STATUSLINE_NOTE="迁移失败（现有配置已保留）"
        echo "warning: statusLine 自动迁移失败（现有配置已保留）" >&2
      fi
    elif [ "$STATUSLINE_STATE" = "custom_preserved" ]; then
      LAUNCHERS_STATUSLINE_NOTE="保留现有非 Sulde 自定义配置"
      echo "warning: 检测到非 Sulde 自定义 statusLine，已保留未覆盖" >&2
    fi
  fi
  echo "Sulde launcher refresh complete: $LAUNCHER_HOME/bin"
  echo "  host provider:     $HOST_PROVIDER"
  if [ -n "$LAUNCHERS_STATUSLINE_NOTE" ]; then
    echo "  statusLine:        $LAUNCHERS_STATUSLINE_NOTE"
  fi
  echo "  model dispatch:    $LAUNCHER_HOME/bin/model-dispatch"
  echo "  intent guardian:   $LAUNCHER_HOME/bin/intent-guardian"
  echo "  sulde-hygiene:     $LAUNCHER_HOME/bin/sulde-hygiene"
  exit 0
fi

mkdir -p "$KB_HOME"
if VENV_PYTHON=$(resolve_venv_python); then
  echo "KB venv already exists; skipping."
else
  echo "Creating KB venv at $KB_HOME/venv"
  if ! python3 -m venv "$KB_HOME/venv"; then
    echo "bootstrap failed: could not create venv; verify python3-venv support and permissions." >&2
    exit 1
  fi
  VENV_PYTHON=$(resolve_venv_python) || {
    echo "bootstrap failed: venv created but no interpreter found (tried bin/python, Scripts/python.exe)." >&2
    exit 1
  }
fi

if "$VENV_PYTHON" -c 'import fastembed, jieba, cryptography, yaml' >/dev/null 2>&1; then
  echo "fastembed, jieba, cryptography, and pyyaml already installed; skipping."
else
  echo "Installing fastembed, jieba, cryptography, and pyyaml into KB venv"
  if ! "$VENV_PYTHON" -m pip install fastembed jieba cryptography pyyaml; then
    echo "bootstrap failed: pip install failed; check network/HF_ENDPOINT and retry." >&2
    exit 1
  fi
fi

if "$VENV_PYTHON" - "$KB_HOME/fastembed_cache" <<'PY' >/dev/null 2>&1
from fastembed import TextEmbedding
from fastembed.rerank.cross_encoder import TextCrossEncoder
import sys

cache = sys.argv[1]
TextEmbedding(model_name="BAAI/bge-small-zh-v1.5", cache_dir=cache, local_files_only=True)
TextCrossEncoder(model_name="BAAI/bge-reranker-base", cache_dir=cache, local_files_only=True)
PY
then
  echo "Embedding and reranker models already available; skipping."
else
  echo "Preloading BAAI/bge-small-zh-v1.5 and BAAI/bge-reranker-base"
  if ! "$VENV_PYTHON" - "$KB_HOME/fastembed_cache" <<'PY'
from fastembed import TextEmbedding
from fastembed.rerank.cross_encoder import TextCrossEncoder
import sys

cache = sys.argv[1]
TextEmbedding(model_name="BAAI/bge-small-zh-v1.5", cache_dir=cache)
TextCrossEncoder(model_name="BAAI/bge-reranker-base", cache_dir=cache)
PY
  then
    echo "bootstrap failed: model preload failed; check network/HF_ENDPOINT and retry." >&2
    exit 1
  fi
fi

if [ -f "$KB_HOME/kb.db" ]; then
  echo "KB index already exists; skipping first build."
else
  echo "Building first KB index"
  if ! SULDE_KB_HOME="$KB_HOME" "$VENV_PYTHON" "$SCRIPT_DIR/kb-index" build; then
    echo "bootstrap failed: initial index build failed; inspect the output above and retry." >&2
    exit 1
  fi
fi

if [ -f "$KB_HOME/memory.db" ]; then
  echo "Session memory database already exists; skipping."
else
  echo "Creating session memory database"
  if ! SULDE_KB_HOME="$KB_HOME" "$VENV_PYTHON" "$SCRIPT_DIR/kb-index" mem-init; then
    echo "bootstrap failed: memory database initialization failed." >&2
    exit 1
  fi
fi

# 生成并验证稳定路径启动器(外部接线指向 bin,插件升级后可检测陈旧派生产物)
if ! "$VENV_PYTHON" "$SCRIPT_DIR/launcher_contract.py" install \
  --home "$LAUNCHER_HOME" --data-home "$KB_HOME" --interpreter-home "$KB_HOME" --source-root "$SOURCE_ROOT"
then
  echo "bootstrap failed: stable launchers did not verify." >&2
  exit 1
fi

STATUSLINE_CONFIGURED=false
STATUSLINE_CONFIG_REASON=""
if [ "$HOST_PROVIDER" = claude ]; then
  if "$VENV_PYTHON" "$SCRIPT_DIR/configure-statusline.py" --install --kb-home "$KB_HOME" &&
     "$VENV_PYTHON" "$SCRIPT_DIR/configure-statusline.py" --check --kb-home "$KB_HOME"; then
    STATUSLINE_CONFIGURED=true
  else
    configure_exit=$?
    STATUSLINE_CONFIG_REASON="配置器退出码 ${configure_exit}（现有非 Sulde 配置会被保留）"
    echo "warning: statusLine 自动接线失败: $STATUSLINE_CONFIG_REASON" >&2
  fi
elif [ "$HOST_PROVIDER" = agy ]; then
  STATUSLINE_CONFIG_REASON="Antigravity (agy) 宿主不使用 Claude Code settings.json"
else
  STATUSLINE_CONFIG_REASON="Codex 宿主不使用 Claude Code settings.json"
fi

echo "Sulde KB bootstrap complete: $KB_HOME"
echo "  host provider:     $HOST_PROVIDER"
if [ "$STATUSLINE_CONFIGURED" = true ]; then
  echo "  statusLine:        已自动接线"
elif [ "$HOST_PROVIDER" = claude ]; then
  echo "  statusLine:        需手工处理: $STATUSLINE_CONFIG_REASON"
else
  echo "  statusLine:        未接线: $STATUSLINE_CONFIG_REASON"
fi
echo "  kb-index:          $LAUNCHER_HOME/bin/kb-index"
echo "  KB MCP:            $LAUNCHER_HOME/bin/sulde-kb-mcp"
echo "  mem-sync:          $LAUNCHER_HOME/bin/mem-sync"
echo "  agy-harvest:       $VENV_PYTHON $SCRIPT_DIR/agy-harvest.py"
echo "  model dispatch:     $LAUNCHER_HOME/bin/model-dispatch"
echo "  intent guardian:   $LAUNCHER_HOME/bin/intent-guardian"
echo "  sulde-hygiene:     $LAUNCHER_HOME/bin/sulde-hygiene"
echo "  全局纪律接线:      $VENV_PYTHON $SCRIPT_DIR/configure-global.py --install --target $HOST_PROVIDER"
