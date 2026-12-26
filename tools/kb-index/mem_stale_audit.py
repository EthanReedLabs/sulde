#!/usr/bin/env python3
"""Offline stale-reference audit for mem_entries with disposable derived JSON cache (zero schema migration)."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
from typing import Any

_TOMBSTONE_RE = re.compile(
    r"删除|移除|删掉|废弃|下线|替换|迁出|改为|\b(?:deprecated|removed|replaced|deleted|retired|migrated)\b",
    re.I,
)
_REF_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_./:-])([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\.(?:py|ts|tsx|js|jsx|kt|swift|dart|go|rs|java|md|yaml|yml|json|sh|ps1|toml))\b"
)


def _load_file_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _kb_home(override: Path | None = None) -> Path:
    if override is not None:
        return override.expanduser().resolve()
    try:
        from sulde.paths import kb_home
        return kb_home().expanduser().resolve()
    except ImportError:
        paths_file = Path(__file__).resolve().parents[2] / "sulde" / "paths.py"
        if paths_file.is_file():
            try:
                return _load_file_module("_sulde_mem_stale_paths", paths_file).kb_home().expanduser().resolve()
            except (ImportError, OSError):
                pass
    configured = os.environ.get("SULDE_KB_HOME")
    if configured:
        return Path(configured).expanduser().resolve()
    sulde_home = os.environ.get("SULDE_HOME")
    if sulde_home:
        return (Path(sulde_home).expanduser() / "data" / "kb").resolve()
    return (Path.home() / ".sulde" / "data" / "kb").resolve()


def _storage_routing():
    try:
        from sulde.storage import routing
        return routing
    except ImportError:
        return _load_file_module("_sulde_mem_stale_storage", Path(__file__).resolve().with_name("storage.py"))


try:
    from sulde.platform import path_guard as _PATH_GUARD
except ImportError:
    _PATH_GUARD = _load_file_module(
        "_sulde_mem_stale_path_guard",
        Path(__file__).resolve().parents[2] / "sulde" / "platform" / "path_guard.py",
    )


def _clean_git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_OPTIONAL_LOCKS="0",
        GIT_TERMINAL_PROMPT="0",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
    )
    return env


def _resolve_project_name(root: Path) -> str:
    resolved = root.expanduser().resolve()
    fallback = resolved.name or "unknown"
    try:
        proc = subprocess.run(
            [
                "git", "--no-pager", "--no-optional-locks", "-c", "core.fsmonitor=",
                "-C", str(resolved), "rev-parse", "--path-format=absolute",
                "--git-common-dir", "--show-toplevel",
            ],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=2, check=False, env=_clean_git_env(),
        )
        lines = proc.stdout.splitlines()
        if proc.returncode == 0 and len(lines) == 2:
            common, toplevel = Path(lines[0]), Path(lines[1])
            if common.is_absolute() and toplevel.is_absolute() and common.is_dir():
                return (common.parent.name if common.name == ".git" else toplevel.name) or fallback
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return fallback


def _tracked_files(root: Path) -> set[str]:
    try:
        proc = subprocess.run(
            ["git", "--no-pager", "--no-lazy-fetch", "--no-optional-locks", "-c", "core.fsmonitor=", "ls-files", "-z"],
            cwd=root, env=_clean_git_env(), capture_output=True, check=False, timeout=10,
        )
        if proc.returncode == 0:
            return {raw.decode("utf-8", errors="replace").replace("\\", "/") for raw in proc.stdout.split(b"\0") if raw}
    except (OSError, subprocess.TimeoutExpired):
        pass
    pg = _PATH_GUARD
    found: set[str] = set()
    for dirpath, dirs, files in os.walk(root, topdown=True, followlinks=False):
        base = Path(dirpath)
        dirs[:] = [
            d for d in dirs
            if d not in {".git", ".worktrees", "node_modules", "__pycache__", ".venv"}
            and not pg.is_reparse_or_symlink(base / d)
        ]
        for name in files:
            p = base / name
            if not pg.is_reparse_or_symlink(p):
                found.add(p.relative_to(root).as_posix())
    return found


def _extract_paths(content: str) -> list[str]:
    out: list[str] = []
    for m in _REF_PATH_RE.finditer(content[:4096]):
        raw = m.group(1)
        if ".." in raw or "://" in content[max(0, m.start() - 5) : m.start()]:
            continue
        cand = raw
        while cand.startswith("./"):
            cand = cand[2:]
        if cand and not cand.startswith("/") and cand not in out:
            out.append(cand)
    return out


def _read_entries(home: Path, project: str) -> list[dict[str, Any]]:
    routing = _storage_routing()
    target = routing.resolve(home)
    if target.backend == "postgres":
        conn = routing.connect_pg(target, readonly=True)
        try:
            rows = conn.execute(
                "SELECT id, project, content, ts FROM memory.mem_entries WHERE project = %s ORDER BY id DESC",
                (project,),
            ).fetchall()
            return [
                {"id": r["id"], "project": r["project"], "content": r["content"] or "", "ts": r["ts"] or ""}
                for r in rows
            ]
        finally:
            conn.close()
    db = home / "memory.db"
    if not db.is_file():
        return []
    conn = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.5)
    try:
        conn.execute("PRAGMA query_only = ON")
        try:
            rows = conn.execute(
                "SELECT id, project, content, ts FROM mem_entries WHERE project = ? ORDER BY id DESC",
                (project,),
            ).fetchall()
        except sqlite3.OperationalError as err:
            if "no such table" in str(err).lower():
                return []
            raise
        return [{"id": r[0], "project": r[1], "content": r[2] or "", "ts": r[3] or ""} for r in rows]
    finally:
        conn.close()


def audit_project_memories(root: Path, project: str, *, home: Path | None = None, write_cache: bool = False) -> dict[str, Any]:
    root_res = root.resolve()
    kb = _kb_home(home)
    tracked = _tracked_files(root_res)
    entries = _read_entries(kb, project)
    stale_map: dict[str, list[str]] = {}
    tombstone_exempt: list[int] = []
    for row in entries:
        content = row["content"]
        refs = _extract_paths(content)
        if not refs:
            continue
        missing = [p for p in refs if p not in tracked and not (root_res / p).exists()]
        if not missing:
            continue
        if _TOMBSTONE_RE.search(content):
            tombstone_exempt.append(int(row["id"]))
        else:
            stale_map[str(row["id"])] = missing

    cache_path = kb / "stale-cache" / f"{hashlib.sha256(project.encode('utf-8')).hexdigest()[:16]}.json"
    report = {
        "schema": "sulde-mem-stale-cache-v1",
        "project": project,
        "root": str(root_res),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "scanned_entries": len(entries),
        "stale_count": len(stale_map),
        "tombstone_exempt_count": len(tombstone_exempt),
        "stale_entries": stale_map,
        "cache_path": str(cache_path),
    }
    if write_cache:
        pg = _PATH_GUARD
        if (
            pg.is_reparse_or_symlink(kb)
            or pg.is_reparse_or_symlink(cache_path.parent)
            or pg.is_reparse_or_symlink(cache_path)
        ):
            print("mem-audit-stale: refused symlink or reparse cache path", file=sys.stderr)
            return report
        cache_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if pg.is_reparse_or_symlink(cache_path.parent) or pg.is_reparse_or_symlink(cache_path):
            print("mem-audit-stale: refused symlink or reparse cache path", file=sys.stderr)
            return report
        raw = (json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
        fd, tmp = tempfile.mkstemp(prefix=".stale-", dir=str(cache_path.parent))
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
                stream.flush()
            if pg.is_reparse_or_symlink(cache_path.parent) or pg.is_reparse_or_symlink(cache_path):
                print("mem-audit-stale: refused symlink or reparse cache path", file=sys.stderr)
                return report
            os.replace(tmp, cache_path)
        finally:
            if os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="kb-index mem-audit-stale", description="Audit stale file refs in mem_entries")
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--project", default="")
    parser.add_argument("--home", type=Path, default=None)
    parser.add_argument("--write-cache", action="store_true")
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)
    project = args.project.strip() or _resolve_project_name(args.root)
    report = audit_project_memories(args.root, project, home=args.home, write_cache=args.write_cache)
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"mem-audit-stale: project={project} scanned={report['scanned_entries']} stale={report['stale_count']} tombstone_exempt={report['tombstone_exempt_count']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
