"""Read-only cross-CLI (Claude <-> Codex <-> AGY) handoff projector with preflight checks.

Zero new persistent state: projects existing git worktree state and closeout/lock
signals into a portable JSON or Markdown handoff while enforcing
``authority_transferred=False`` and stripping all host-bound ``session_id`` fields.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
from typing import Any

try:
    from sulde.paths import kb_home
    from sulde.platform.file_lock import lock_exclusive_nonblocking, unlock
    from sulde.platform.path_guard import open_regular_lock
except ModuleNotFoundError:
    import sulde_paths as _bootstrap  # noqa: F401
    from sulde.paths import kb_home
    from sulde.platform.file_lock import lock_exclusive_nonblocking, unlock
    from sulde.platform.path_guard import open_regular_lock

SCHEMA = "sulde-cross-cli-handoff-v1"
SUPPORTED_HOSTS = ("claude", "codex", "agy")
_STRIPPED_KEYS = frozenset({
    "session_id",
    "sessionId",
    "conversation_id",
    "conversationId",
    "thread_id",
    "CODEX_THREAD_ID",
    "CLAUDE_SESSION_ID",
    "ANTIGRAVITY_CONVERSATION_ID",
})
_STATUS_TO_UPH = {
    "ready": "READY",
    "completed": "DONE",
    "passed": "DONE",
    "blocked": "BLOCKED",
    "failed": "FAILED",
    "degraded": "NEEDS_ATTENTION",
    "in_progress": "IN_PROGRESS",
}


def _strip_session_ids(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            k: _strip_session_ids(v)
            for k, v in value.items()
            if k not in _STRIPPED_KEYS
        }
    if isinstance(value, list):
        return [_strip_session_ids(item) for item in value]
    return value


def _git_preflight(workspace: Path) -> dict[str, Any]:
    if not workspace.is_dir():
        return {"available": False, "clean": False, "branch": "", "head": "", "dirty_count": 0}
    try:
        branch_proc = subprocess.run(
            ["git", "-C", str(workspace), "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5, check=False,
        )
        head_proc = subprocess.run(
            ["git", "-C", str(workspace), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5, check=False,
        )
        status_proc = subprocess.run(
            ["git", "-C", str(workspace), "status", "--porcelain"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {"available": False, "clean": False, "branch": "", "head": "", "dirty_count": 0}
    if branch_proc.returncode != 0:
        return {"available": False, "clean": False, "branch": "", "head": "", "dirty_count": 0}
    dirty_lines = [ln for ln in status_proc.stdout.splitlines() if ln.strip()]
    return {
        "available": True,
        "clean": len(dirty_lines) == 0,
        "branch": branch_proc.stdout.strip(),
        "head": head_proc.stdout.strip(),
        "dirty_count": len(dirty_lines),
    }


def _active_locks_preflight(home: Path) -> list[str]:
    busy: list[str] = []
    for candidate in (home / "build.lock", home / "advisory" / ".observations.lock"):
        try:
            if not candidate.is_file():
                continue
            with open_regular_lock(candidate, stop_at=home) as handle:
                try:
                    lock_exclusive_nonblocking(handle)
                except BlockingIOError:
                    busy.append(candidate.name)
                else:
                    unlock(handle)
        except OSError:
            continue
    return busy


def project_handoff(
    workspace: Path,
    *,
    source_host: str,
    target_host: str,
    closeout: dict[str, Any] | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    """Build a strictly read-only, session-stripped cross-CLI handoff projection."""
    src = source_host.strip().lower()
    dst = target_host.strip().lower()
    if src not in SUPPORTED_HOSTS or dst not in SUPPORTED_HOSTS:
        raise ValueError(f"unsupported handoff host pair: {source_host!r} -> {target_host!r}")
    root = workspace.expanduser().resolve()
    resolved_home = Path(home or kb_home()).expanduser().resolve()
    git_state = _git_preflight(root)
    busy_locks = _active_locks_preflight(resolved_home)
    sanitized_closeout = _strip_session_ids(closeout or {})
    raw_status = str(sanitized_closeout.get("status") or ("ready" if git_state["clean"] else "in_progress")).lower()
    return {
        "schema": SCHEMA,
        "read_only": True,
        "authority_transferred": False,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source_host": src,
        "target_host": dst,
        "workspace": str(root),
        "uph_status": _STATUS_TO_UPH.get(raw_status, "IN_PROGRESS"),
        "preflight": {
            "worktree": git_state,
            "active_locks": busy_locks,
            "handoff_safe": bool(git_state["clean"] and not busy_locks),
        },
        "closeout": sanitized_closeout,
    }


def render_handoff_markdown(projection: dict[str, Any]) -> str:
    """Render a cross-CLI handoff projection as concise Markdown."""
    wt = projection["preflight"]["worktree"]
    locks = projection["preflight"]["active_locks"]
    lines = [
        f"# Cross-CLI Handoff ({projection['source_host']} -> {projection['target_host']})",
        "",
        f"- **Workspace**: `{projection['workspace']}`",
        f"- **Branch / HEAD**: `{wt.get('branch') or 'unknown'}` @ `{wt.get('head') or 'unknown'}`",
        f"- **Worktree Clean**: `{wt.get('clean')}` (dirty: `{wt.get('dirty_count', 0)}`)",
        f"- **Active Locks**: `{', '.join(locks) if locks else 'none'}`",
        f"- **UPH Status**: `{projection['uph_status']}`",
        f"- **Authority Transferred**: `{projection['authority_transferred']}` (session IDs stripped)",
    ]
    if projection.get("closeout"):
        lines.extend(["", "## Closeout Summary", "```json", json.dumps(projection["closeout"], ensure_ascii=False, indent=2), "```"])
    return "\n".join(lines) + "\n"
