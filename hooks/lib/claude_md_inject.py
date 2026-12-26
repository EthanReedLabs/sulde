"""claude_md_inject — SessionStart hook.

Injects the top N lines of the project CLAUDE.md into the session via the
`additionalContext` field of the SessionStart hook payload (Q2 protocol-
verified 2026-05-25; the `statusMessage` field is NOT part of the official
protocol — first WebFetch report was wrong, second WebFetch confirmed).

Also runs optional baseline / health scripts and includes their stdout
prefixed with a banner so the agent can see project state at session
start without polling.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

try:
    from sulde.platform import path_guard as _path_guard
except ModuleNotFoundError:
    _pg_name = "_sulde_claude_md_path_guard"
    _path_guard = sys.modules.get(_pg_name)
    if _path_guard is None:
        _pg_spec = importlib.util.spec_from_file_location(
            _pg_name, Path(__file__).resolve().parents[2] / "sulde" / "platform" / "path_guard.py"
        )
        if _pg_spec is None or _pg_spec.loader is None:
            raise
        _path_guard = importlib.util.module_from_spec(_pg_spec)
        sys.modules[_pg_name] = _path_guard
        _pg_spec.loader.exec_module(_path_guard)

has_symlink_ancestor = _path_guard.has_symlink_ancestor
is_reparse_or_symlink = _path_guard.is_reparse_or_symlink
read_bounded_regular_bytes = _path_guard.read_bounded_regular_bytes
from sulde_common import SuldeConfig

DEFAULT_INJECT_LINES = 60
MAX_CLAUDE_MD_BYTES = 128 * 1024


def _is_within_root(target: Path, project_root: Path) -> bool:
    try:
        root_resolved = project_root.resolve(strict=True)
        if is_reparse_or_symlink(target) or has_symlink_ancestor(target, stop_at=root_resolved):
            return False
        resolved = target.resolve(strict=True)
        return resolved.is_relative_to(root_resolved)
    except (OSError, ValueError):
        return False


def _native_rules_already_loaded(config: SuldeConfig, payload: dict[str, Any]) -> bool:
    """Skip redundant CLAUDE.md injection when the active host already loads native rules."""
    client = str(payload.get("client") or "").strip().lower()
    if not client and any(
        os.environ.get(key) for key in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_SESSION_ID")
    ):
        client = "claude"
    cwd_raw = payload.get("cwd") or payload.get("working_directory")
    if isinstance(cwd_raw, str) and cwd_raw.strip():
        try:
            cwd_resolved = Path(cwd_raw.strip()).expanduser().resolve()
            root_resolved = config.project_root.resolve()
            same_workspace = cwd_resolved == root_resolved or cwd_resolved.is_relative_to(root_resolved)
        except OSError:
            same_workspace = False
    else:
        same_workspace = True
    if not same_workspace:
        return False
    if client == "claude":
        return True
    if client in {"codex", "agy"}:
        native_names = ("AGENTS.md",) if client == "codex" else ("AGENTS.md", "GEMINI.md")
        return any((config.project_root / name).is_file() for name in native_names)
    return False


def run(config: SuldeConfig, payload: dict[str, Any]) -> None:
    sections: list[str] = []

    claude_md = config.project_root / "CLAUDE.md"
    if (
        claude_md.exists()
        and _is_within_root(claude_md, config.project_root)
        and not _native_rules_already_loaded(config, payload)
    ):
        lines_n = _inject_lines_setting(config)
        head = _read_head(claude_md, lines_n)
        if head:
            sections.append(
                f"# CLAUDE.md head ({lines_n} lines) — for full content cat CLAUDE.md\n"
                f"{head}"
            )

    baseline_out = _run_optional_script(config, "baseline_script")
    if baseline_out:
        sections.append(f"# baseline\n{baseline_out}")

    health_out = _run_optional_script(config, "health_script")
    if health_out:
        sections.append(f"# health\n{health_out}")

    if not sections:
        return

    additional_context = "\n\n---\n\n".join(sections)
    payload_out = {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": additional_context,
        }
    }
    sys.stdout.write(json.dumps(payload_out, ensure_ascii=False) + "\n")
    return


# ─── helpers ────────────────────────────────────────────────────────────────

def _inject_lines_setting(config: SuldeConfig) -> int:
    raw = config.raw.get("session_baseline", {}) if isinstance(config.raw, dict) else {}
    value = raw.get("claude_md_inject_lines", DEFAULT_INJECT_LINES) if isinstance(raw, dict) else DEFAULT_INJECT_LINES
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = DEFAULT_INJECT_LINES
    return max(1, min(n, 500))


def _read_head(path: Path, n: int) -> str:
    try:
        raw = read_bounded_regular_bytes(path, limit=MAX_CLAUDE_MD_BYTES)
        text = raw.decode("utf-8", errors="replace")
    except OSError:
        return ""
    return "".join(text.splitlines(keepends=True)[:n])


def _script_command(script_path: Path) -> list[str]:
    suffix = script_path.suffix.lower()
    if suffix == ".py":
        return [sys.executable, "-B", str(script_path)]
    if suffix == ".ps1" and os.name == "nt":
        return ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script_path)]
    return ["bash", str(script_path)]


def _run_optional_script(config: SuldeConfig, key: str) -> str:
    raw = config.raw.get("session_baseline", {}) if isinstance(config.raw, dict) else {}
    if not isinstance(raw, dict):
        return ""
    script = raw.get(key)
    if not script:
        return ""
    script_path = Path(str(script))
    if not script_path.is_absolute():
        script_path = config.project_root / script_path
    if not script_path.exists() or not _is_within_root(script_path, config.project_root):
        return ""
    resolved_script = script_path.resolve()
    try:
        proc = subprocess.run(
            _script_command(resolved_script),
            cwd=str(config.project_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"(sulde: {key} failed: {exc})"
    out = proc.stdout.strip()
    if not out and proc.returncode != 0:
        return f"(sulde: {key} returned {proc.returncode})"
    return out
