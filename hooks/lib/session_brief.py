"""Deterministic, best-effort SessionStart situation brief."""

from __future__ import annotations

import importlib.util
import os
import re
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timezone
from functools import lru_cache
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


def project_name(cwd: Any) -> str:
    """Resolve repo/worktree project name via pure-Python .git walk (no git subprocess)."""
    if not isinstance(cwd, (str, Path)) or not str(cwd).strip():
        return "unknown"
    raw = Path(cwd)
    fallback = raw.name or "unknown"
    try:
        cur = raw.expanduser().resolve()
        if not cur.is_dir():
            return fallback
        for parent in (cur, *cur.parents):
            dot_git = parent / ".git"
            if dot_git.is_dir():
                return parent.name or fallback
            if dot_git.is_file():
                line = dot_git.read_text(encoding="utf-8", errors="replace")[:4096].strip()
                if not line.startswith("gitdir:"):
                    return fallback
                raw_dir = line.split(":", 1)[1].strip()
                git_dir = Path(raw_dir) if Path(raw_dir).is_absolute() else (parent / raw_dir)
                git_dir = git_dir.resolve()
                common_file = git_dir / "commondir"
                if common_file.is_file():
                    rel_common = common_file.read_text(encoding="utf-8", errors="replace")[:4096].strip()
                    if rel_common:
                        common_dir = (
                            Path(rel_common) if Path(rel_common).is_absolute() else (git_dir / rel_common)
                        ).resolve()
                        return (common_dir.parent.name if common_dir.name == ".git" else parent.name) or fallback
                if git_dir.parent.name == "worktrees" and git_dir.parent.parent.name == ".git":
                    return git_dir.parent.parent.parent.name or fallback
                return parent.name or fallback
        return fallback
    except OSError:
        return fallback


MAX_BRIEF_CHARS = 600
MAX_CONCLUSION_CHARS = 160
SQLITE_TIMEOUT_SECONDS = 0.02
PENDING_MARKERS = (
    "（待 /sediment 处理）",
    "（待 /sediment 人工处理）",  # legacy read compatibility
)


def _home() -> Path:
    configured = os.environ.get("SULDE_KB_HOME")
    return (
        Path(configured).expanduser()
        if configured
        else Path.home() / ".sulde" / "data" / "kb"
    )


def _clean(value: Any, maximum: int) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if len(text) <= maximum:
        return text
    return text[: max(0, maximum - 1)].rstrip() + "…"


def _active(cwd: Path) -> list[str]:
    try:
        lines = (cwd / ".codex-agent" / "ACTIVE.md").read_text(
            encoding="utf-8", errors="replace"
        ).splitlines()
        slugs = []
        for line in lines:
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            fields = [field.strip() for field in stripped.split("|")]
            if any(field == "完成" or field.startswith("完成(") for field in fields[1:]):
                continue
            slug = re.sub(r"^(?:[-*+]\s+|\[[ xX]\]\s*)+", "", fields[0]).strip()
            if slug:
                slugs.append(_clean(slug, 28))
        return slugs
    except Exception:
        return []


def _memory(cwd: Path, *, proj_name: str | None = None) -> tuple[str, str, list[str]]:
    home = _home()
    resolved_project = proj_name if proj_name is not None else project_name(cwd)
    if os.environ.get("SULDE_STORAGE_CONFIG") or (home / "storage.json").exists() or (home / "storage.json").is_symlink():
        try:
            observer = _pg_observer()
            if observer.target_for(home).backend == "postgres":
                conclusion, timestamp, edges = observer.brief(home, (resolved_project, str(cwd)))
                return (_clean(conclusion, MAX_CONCLUSION_CHARS), timestamp,
                        [_clean(f"{src}-{rel}->{dst}", 48) for src, rel, dst in edges])
        except Exception:
            return "", "", []  # Configured PG failure never consults an old SQLite file.
    database = _home() / "memory.db"
    if not database.is_file():
        return "", "", []
    connection: sqlite3.Connection | None = None
    try:
        uri = database.resolve().as_uri() + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=SQLITE_TIMEOUT_SECONDS)
        connection.execute("PRAGMA query_only = ON")
        connection.execute("PRAGMA busy_timeout = 20")
        projects = (resolved_project, str(cwd))
        try:
            latest = connection.execute(
                """
                SELECT content, ts
                FROM mem_entries
                WHERE project IN (?, ?) AND role = 'assistant'
                ORDER BY ts DESC, id DESC
                LIMIT 1
                """,
                projects,
            ).fetchone()
        except sqlite3.OperationalError as error:
            if "locked" in str(error).lower():
                return "", "", []
            latest = None
        try:
            edges = connection.execute(
                """
                SELECT g.src, g.rel, g.dst
                FROM mem_edges g
                JOIN mem_entries e ON e.id = g.entry_id
                WHERE e.project IN (?, ?)
                ORDER BY g.ts DESC, g.id DESC
                LIMIT 3
                """,
                projects,
            ).fetchall()
        except sqlite3.Error:
            edges = []
        conclusion = _clean(latest[0], MAX_CONCLUSION_CHARS) if latest else ""
        timestamp = str(latest[1]) if latest else ""
        decisions = [_clean(f"{src}-{rel}->{dst}", 48) for src, rel, dst in edges]
        return conclusion, timestamp, decisions
    except Exception:
        return "", "", []
    finally:
        if connection is not None:
            try:
                connection.close()
            except Exception:
                pass


@lru_cache(maxsize=1)
def _pg_observer():
    path = Path(__file__).resolve().parents[2] / "tools" / "kb-index" / "pg_observe.py"
    return _load_local("_sulde_pg_observe", path)


def _pending_candidates() -> int:
    try:
        return sum(
            1
            for line in (_home() / "distill-candidates.md").read_text(
                encoding="utf-8", errors="replace"
            ).splitlines()
            if line.lstrip().startswith("- ")
            and any(line.rstrip().endswith(marker) for marker in PENDING_MARKERS)
        )
    except Exception:
        return 0


def _fleet_stalled() -> int:
    try:
        root = Path(__file__).resolve().parents[2]
        path = root / "scripts" / "kb" / "fleet.py"
        spec = importlib.util.spec_from_file_location("_sulde_session_brief_fleet", path)
        if spec is None or spec.loader is None:
            return 0
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return max(0, int(module.collect_task_summary().get("fleet_stalled", 0)))
    except Exception:
        return 0


def _relative_time(value: str) -> str:
    if not value:
        return "无"
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        seconds = max(0, int((datetime.now(timezone.utc) - parsed).total_seconds()))
        if seconds < 60:
            return "刚刚"
        if seconds < 3600:
            return f"{seconds // 60}分钟前"
        if seconds < 86400:
            return f"{seconds // 3600}小时前"
        return f"{seconds // 86400}天前"
    except Exception:
        return "未知"


def _active_text(slugs: list[str]) -> str:
    if not slugs:
        return "无"
    counts = Counter(slugs)
    values = [f"{slug}×{count}" for slug, count in counts.items()]
    if len(values) > 4:
        return ",".join(values[:4]) + f",另{len(values) - 4}项"
    return ",".join(values)


def _baseline_migrations(cwd: Path) -> dict[str, int]:
    """O(1) baseline read for remaining ratchet migration counts (best-effort, < 3ms)."""
    try:
        path = cwd / ".sulde-hygiene-baseline.json"
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 4 * 1024 * 1024:
            return {}
        import json
        payload = json.loads(path.read_text(encoding="utf-8"))
        entries = payload.get("entries") if isinstance(payload, dict) else None
        if not isinstance(entries, dict):
            return {}
        totals: dict[str, int] = {}
        for entry in entries.values():
            if not isinstance(entry, dict) or entry.get("kind") != "migration_legacy_ref":
                continue
            sym, metric = entry.get("symbol"), entry.get("metric")
            if isinstance(sym, str) and sym and not isinstance(metric, bool) and isinstance(metric, int) and metric > 0:
                totals[sym] = totals.get(sym, 0) + metric
        return dict(sorted(totals.items()))
    except (OSError, UnicodeError, ValueError):
        return {}


def build(cwd: str | os.PathLike[str]) -> str:
    """Build a compact brief; every source fails closed and independently."""
    try:
        project = Path(cwd).expanduser().resolve()
    except Exception:
        project = Path.cwd()

    proj_name = project_name(project)
    active = _active(project)
    conclusion, timestamp, decisions = _memory(project, proj_name=proj_name)
    migrations = _baseline_migrations(project)
    # 安静原则:项目维度信号全空即闭嘴——候选/滞留是全局信号,
    # 不该让一个陌生项目替全世界开口
    if not (active or conclusion or decisions or migrations):
        return ""

    candidates = _pending_candidates()
    stalled = _fleet_stalled()

    brief = (
        f"[sulde-brief] 项目 {_clean(proj_name, 48)}"
        f" | 上次会话陈述({_relative_time(timestamp)}): {conclusion or '无'}"
        f" | 未完结: {_active_text(active)}"
        f" | 近期决策: {';'.join(decisions) if decisions else '无'}"
        f" | 待办: 候选{candidates}条·滞留{stalled}"
    )
    if migrations:
        rendered = ",".join(f"{_clean(k, 24)}={v}" for k, v in list(migrations.items())[:4])
        brief += f" | 基线迁移余量: {rendered}"
    home = _home()
    if os.environ.get("SULDE_STORAGE_CONFIG") or (home / "storage.json").exists() or (home / "storage.json").is_symlink():
        try:
            view = _pg_observer().identity(home)
            brief += f" | store:{view['storage_backend']}:{view['storage_store_id']}"
        except Exception:
            brief += " | store:configured_unavailable"
    if len(brief) <= MAX_BRIEF_CHARS:
        return brief
    return brief[: MAX_BRIEF_CHARS - 1].rstrip() + "…"
