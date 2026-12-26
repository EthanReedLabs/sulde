"""Clear per-session KB recall dedup state before context compaction."""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from typing import Any


def _state_dir() -> Path:
    """Resolve KB home via sulde.paths.kb_home(), with pure-stdlib fallback."""
    try:
        from sulde.paths import kb_home
        return kb_home()
    except ImportError:
        pass
    configured = os.environ.get("SULDE_KB_HOME")
    if configured:
        return Path(configured).expanduser()
    sulde_home = os.environ.get("SULDE_HOME")
    if sulde_home:
        return Path(sulde_home).expanduser() / "data" / "kb"
    return Path.home() / ".sulde" / "data" / "kb"


def _safe_session_id(session_id: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", session_id)[:100]
    if not safe or safe in {".", ".."}:
        return hashlib.sha256(session_id.encode("utf-8")).hexdigest()
    return safe


def run(payload: dict[str, Any]) -> None:
    try:
        session_id = str(payload.get("session_id") or payload.get("sessionId") or "").strip()
        if not session_id:
            return
        base = _state_dir()
        path = base / "session-recall" / f"{_safe_session_id(session_id)}.json"
        if not path.is_symlink():
            path.unlink(missing_ok=True)
        flag_dir = base / "advisory" / "compacted"
        flag_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
        flag_path = flag_dir / f"{digest}.flag"
        if not flag_path.is_symlink():
            flag_path.write_text("1\n", encoding="utf-8")
    except Exception:
        return
