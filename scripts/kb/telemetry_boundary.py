"""Host capability boundary attribution for AGY /swarm zero-hook sessions."""

from __future__ import annotations

import os
from pathlib import Path
import stat
from typing import Any, Mapping

try:
    from sulde.platform.path_guard import is_reparse_or_symlink as _is_reparse_or_symlink
except ImportError:
    _is_reparse_or_symlink = None  # type: ignore[assignment]


HOOK_CAPABLE_SESSION_TYPES: tuple[str, ...] = (
    "top_level",
    "invoke_subagent",
    "codex",
    "claude",
)
AGY_SESSION_TYPES: tuple[str, ...] = (
    "top_level",
    "invoke_subagent",
    "swarm_worker",
)
FALLBACK_MODE = "static_rules_and_coordinator_gate"
_FILE_ATTR_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
_MAX_RULES_SCAN = 32


def _unsafe_path(path: Path) -> bool:
    if _is_reparse_or_symlink is not None:
        return bool(_is_reparse_or_symlink(path))
    try:
        is_junc = getattr(os.path, "isjunction", None)
        if path.is_symlink() or (callable(is_junc) and is_junc(path)):
            return True
        st = os.lstat(path)
        return stat.S_ISLNK(st.st_mode) or bool(
            getattr(st, "st_file_attributes", 0) & _FILE_ATTR_REPARSE
        )
    except (FileNotFoundError, NotADirectoryError):
        return False
    except (OSError, ValueError):
        return True


def _has_unsafe_ancestor(path: Path, stop_at: Path) -> bool:
    try:
        rel = path.relative_to(stop_at)
    except ValueError:
        return _unsafe_path(path)
    cur = stop_at
    if _unsafe_path(cur):
        return True
    for part in rel.parts:
        cur = cur / part
        if _unsafe_path(cur):
            return True
    return False


def _safe_regular_file(path: Path, *, stop_at: Path) -> bool:
    if _has_unsafe_ancestor(path, stop_at):
        return False
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def _dir_has_regular_markdown(directory: Path, *, stop_at: Path) -> bool:
    if _has_unsafe_ancestor(directory, stop_at):
        return False
    try:
        if not stat.S_ISDIR(os.lstat(directory).st_mode):
            return False
        with os.scandir(directory) as entries:
            for idx, entry in enumerate(entries):
                if idx >= _MAX_RULES_SCAN:
                    break
                if entry.name.endswith(".md") and _safe_regular_file(
                    Path(entry.path), stop_at=stop_at
                ):
                    return True
    except OSError:
        return False
    return False


def _probe_static_rules_fallback(
    *,
    home_dir: Path | None = None,
    workspace_root: Path | None = None,
) -> dict[str, Any]:
    """Read-only, symlink-safe boolean probe of static rules fallback surfaces."""
    resolved_home = Path(home_dir) if home_dir is not None else Path.home()
    global_candidates = (
        resolved_home / ".gemini" / "GEMINI.md",
        resolved_home / ".claude" / "CLAUDE.md",
        resolved_home / ".codex" / "AGENTS.md",
    )
    plugin_candidates = (
        resolved_home / ".gemini" / "antigravity" / "plugins" / "sulde" / "CLAUDE.md",
        resolved_home / ".gemini" / "antigravity-cli" / "plugins" / "sulde" / "CLAUDE.md",
        resolved_home / ".gemini" / "antigravity" / "plugins" / "sulde" / "spec" / "task-authoring.md",
        resolved_home / ".claude" / "plugins" / "sulde" / "CLAUDE.md",
        resolved_home / ".sulde" / "rules.md",
    )
    global_present = any(
        _safe_regular_file(path, stop_at=resolved_home) for path in global_candidates
    )
    plugin_present = any(
        _safe_regular_file(path, stop_at=resolved_home) for path in plugin_candidates
    )
    project_agents_present = False
    resolved_ws = Path(workspace_root) if workspace_root is not None else None
    if resolved_ws is not None and not _unsafe_path(resolved_ws):
        project_agents_present = _safe_regular_file(
            resolved_ws / "AGENTS.md", stop_at=resolved_ws
        )
        if not plugin_present:
            plugin_present = _safe_regular_file(
                resolved_ws / "CLAUDE.md", stop_at=resolved_ws
            ) or _dir_has_regular_markdown(
                resolved_ws / ".claude" / "rules", stop_at=resolved_ws
            )
    return {
        "checked": True,
        "global_rules_present": global_present,
        "plugin_rules_present": plugin_present,
        "project_agents_md_present": project_agents_present,
        "fallback_mode": FALLBACK_MODE,
    }


def _safe_nonneg_int(mapping: Mapping[str, Any] | None, key: str) -> int:
    if not isinstance(mapping, Mapping):
        return 0
    raw = mapping.get(key, 0)
    return raw if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0 else 0


def build_swarm_boundary_summary(
    cov_types: Mapping[str, Mapping[str, Any]],
    *,
    home_dir: Path | None = None,
    workspace_root: Path | None = None,
) -> dict[str, Any]:
    """Isolate Hook-capable session coverage from AGY /swarm zero-hook host boundaries."""
    hc_sessions = sum(
        _safe_nonneg_int(cov_types.get(st), "sessions") for st in HOOK_CAPABLE_SESSION_TYPES
    )
    hc_covered = sum(
        _safe_nonneg_int(cov_types.get(st), "hook_covered_sessions")
        for st in HOOK_CAPABLE_SESSION_TYPES
    )
    hc_rate = round(100.0 * hc_covered / hc_sessions, 1) if hc_sessions else 0.0

    sw_rec = cov_types.get("swarm_worker")
    sw_sessions = _safe_nonneg_int(sw_rec, "sessions")
    sw_covered = _safe_nonneg_int(sw_rec, "hook_covered_sessions")
    agy_total = sum(
        _safe_nonneg_int(cov_types.get(st), "sessions") for st in AGY_SESSION_TYPES
    )
    share_of_agy_pct = round(100.0 * sw_sessions / agy_total, 1) if agy_total else 0.0

    return {
        "hook_capable_coverage": {
            "sessions": hc_sessions,
            "hook_covered_sessions": hc_covered,
            "coverage_rate_pct": hc_rate,
        },
        "swarm_worker_boundary": {
            "zero_hook_host_boundary": True,
            "sessions": sw_sessions,
            "agy_total_sessions": agy_total,
            "share_of_agy_pct": share_of_agy_pct,
            "hook_covered_sessions": sw_covered,
            "alarm_suppressed_by_host_boundary": True,
            "static_rules_fallback": _probe_static_rules_fallback(
                home_dir=home_dir,
                workspace_root=workspace_root,
            ),
        },
    }
