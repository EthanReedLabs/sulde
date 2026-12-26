"""Stale-while-revalidate KB index freshness check for SessionStart."""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _load_local(name: str, path: Path):
    cached = sys.modules.get(name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module


try:
    kb_cli = _load_local("_sulde_hook_kb_cli", Path(__file__).resolve().with_name("kb_cli.py"))
except (ImportError, OSError) as error:  # pragma: no cover - installation damage
    kb_cli = None  # type: ignore[assignment]
    _KB_CLI_IMPORT_ERROR = f"{type(error).__name__}: {error}"
else:
    _KB_CLI_IMPORT_ERROR = ""

_manifest = _load_local(
    "_sulde_corpus_manifest",
    Path(__file__).resolve().parents[2] / "tools" / "kb-index" / "corpus_manifest.py",
)
ManifestError = _manifest.ManifestError
load_manifest = _manifest.load_manifest


LOCK_MAX_AGE_SECONDS = 10 * 60
BUILD_TIMEOUT_SECONDS = 10 * 60
WARMUP_TIMEOUT_SECONDS = 60


def _plugin_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _state_dir() -> Path:
    """Mirror the KB index common module without importing its dependency tree."""
    configured = os.environ.get("SULDE_KB_HOME")
    if configured:
        return Path(configured).expanduser()
    return Path.home() / ".sulde" / "data" / "kb"


def _indexed_fingerprint(database: Path) -> str | None:
    if not database.is_file():
        return None
    try:
        connection = sqlite3.connect(database)
        row = connection.execute(
            "SELECT value FROM meta WHERE key = 'corpus_fingerprint'"
        ).fetchone()
        connection.close()
        return str(row[0]) if row else None
    except (OSError, sqlite3.Error):
        return None


def _corpus_fingerprint(root: Path) -> str | None:
    try:
        return load_manifest(root, verify_files=True).corpus_sha256
    except (OSError, UnicodeError, ManifestError):
        return None


def _emit_triggered() -> None:
    output = {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": "[sulde-kb] KB 索引缺失或陈旧，已触发后台增量重建。",
        }
    }
    sys.stdout.write(json.dumps(output, ensure_ascii=False) + "\n")


def _trace(log_path: Path, status: str, detail: str = "") -> None:
    ts = datetime.now(timezone.utc).isoformat()
    message = f"{ts} [sulde-kb-cli] status={status}"
    if detail:
        message += f" detail={detail[-500:]}"
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as stream:
            stream.write(message + "\n")
    except OSError:
        try:
            sys.stderr.write(message + "\n")
        except (OSError, ValueError):
            return


def _acquire_build_lock(lock: Path) -> bool:
    """Check OS exclusive lock held by kb_cli._supervise without deleting live locks."""
    if kb_cli is not None and hasattr(kb_cli, "build_lock_busy"):
        return not kb_cli.build_lock_busy(lock)
    try:
        if lock.exists() and time.time() - lock.stat().st_mtime < LOCK_MAX_AGE_SECONDS:
            return False
        return True
    except OSError:
        return False


def run(_payload: dict[str, Any]) -> None:
    root = _plugin_root()
    state = _state_dir()
    database = state / "kb.db"
    log_path = state / "build.log"
    if kb_cli is None:
        _trace(log_path, "module_unavailable", _KB_CLI_IMPORT_ERROR)
        return
    independent = kb_cli.independent_index_state(database)
    if independent is None:
        current_fingerprint = _corpus_fingerprint(root)
        stale = current_fingerprint is not None and _indexed_fingerprint(database) != current_fingerprint
    else:
        stale = independent["stale"] is True
        if independent.get("error"):
            _trace(log_path, "knowledge_state_unavailable", independent["error"])
    lock = state / "build.lock"
    triggered = False
    if stale and _acquire_build_lock(lock):
        triggered = kb_cli.spawn_cli(
            root,
            state,
            "build",
            timeout=BUILD_TIMEOUT_SECONDS,
            log_path=log_path,
        ).started
    kb_cli.spawn_cli(
        root,
        state,
        "search",
        ["warmup", "-k", "1"],
        timeout=WARMUP_TIMEOUT_SECONDS,
        log_path=log_path,
    )
    if triggered:
        _emit_triggered()
