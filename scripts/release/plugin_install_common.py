"""Shared atomic snapshot, rollback, seal detection, and tree digest helpers for Sulde installers."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

from sulde.platform.path_guard import is_reparse_or_symlink

ELIGIBLE_DEPLOYMENT_STATES = frozenset({
    "installed_degraded",
    "installed_live_unverified",
    "generation_verified",
})


def read_json_object(path: Path) -> dict[str, Any] | None:
    if not os.path.lexists(path) or is_reparse_or_symlink(path) or not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def tree_digest(root: Path) -> str:
    """Compute canonical SHA-256 over all files in a runtime directory."""
    sha = hashlib.sha256()
    resolved = root.resolve()
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(resolved):
        dirnames[:] = sorted(d for d in dirnames if d not in {".git", "__pycache__"})
        for name in sorted(filenames):
            candidate = Path(dirpath) / name
            if candidate.is_file() and not candidate.is_symlink():
                files.append(candidate)
    for path in sorted(files, key=lambda p: p.relative_to(resolved).as_posix()):
        rel = path.relative_to(resolved).as_posix().encode("utf-8")
        sha.update(len(rel).to_bytes(8, "big"))
        sha.update(rel)
        data = path.read_bytes()
        sha.update(len(data).to_bytes(8, "big"))
        sha.update(data)
    return sha.hexdigest()


def snapshot_paths(paths: dict[str, Path], backup_root: Path) -> dict[str, dict[str, Any]]:
    """Snapshot existing files or directories into ``backup_root`` for transactional rollback."""
    backup_root.mkdir(parents=True, exist_ok=True)
    records: dict[str, dict[str, Any]] = {}
    for label, target in paths.items():
        if not os.path.lexists(target):
            records[label] = {"existed": False, "target": target, "is_dir": False, "backup": None}
            continue
        if is_reparse_or_symlink(target):
            raise ValueError(f"refusing symlink or reparse snapshot target: {target}")
        dst = backup_root / label
        if target.is_dir():
            shutil.copytree(target, dst, symlinks=False)
            records[label] = {"existed": True, "target": target, "is_dir": True, "backup": dst}
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target, dst)
            records[label] = {"existed": True, "target": target, "is_dir": False, "backup": dst}
    return records


def _unlink_reparse_entry(path: Path) -> None:
    """Remove a symlink, Windows junction, or reparse point without following it."""
    if path.is_symlink():
        try:
            path.unlink()
            return
        except OSError:
            os.rmdir(path)
            return
    try:
        os.rmdir(path)
    except OSError:
        path.unlink()


def _assert_no_reparse_entries(root: Path) -> None:
    """Reject *root* or any descendant that is a symlink, junction, or reparse point."""
    if is_reparse_or_symlink(root) or not root.is_dir():
        raise ValueError(f"refusing non-directory or reparse path: {root}")
    stack = [root]
    while stack:
        current = stack.pop()
        for child in current.iterdir():
            if is_reparse_or_symlink(child):
                raise ValueError(f"refusing symlink or reparse entry: {child}")
            if child.is_dir():
                stack.append(child)


def _clear_directory_contents(target: Path) -> None:
    """Remove removable children inside *target* without deleting *target* or following links."""
    if is_reparse_or_symlink(target) or not target.is_dir():
        raise ValueError(f"refusing to clear non-directory or reparse path: {target}")
    for child in list(target.iterdir()):
        if is_reparse_or_symlink(child):
            _unlink_reparse_entry(child)
        elif child.is_dir():
            _clear_directory_contents(child)
            try:
                child.rmdir()
            except OSError:
                if any(child.iterdir()):
                    raise
        else:
            child.unlink()


def sync_directory_in_place(source: Path, target: Path) -> None:
    """Replace *target* contents with *source* without deleting an in-use *target* root."""
    _assert_no_reparse_entries(source)
    if os.path.lexists(target):
        if is_reparse_or_symlink(target) or not target.is_dir():
            raise ValueError(f"refusing non-directory or reparse target: {target}")
        _clear_directory_contents(target)
    else:
        target.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source, target, symlinks=False, dirs_exist_ok=True)


def _restore_entry(entry: dict[str, Any]) -> None:
    target: Path = entry["target"]
    keep_dir = False
    if os.path.lexists(target):
        if is_reparse_or_symlink(target):
            _unlink_reparse_entry(target)
        elif target.is_dir():
            try:
                shutil.rmtree(target)
            except OSError:
                if not (entry["existed"] and entry["is_dir"] and target.is_dir() and not is_reparse_or_symlink(target)):
                    raise
                keep_dir = True
        else:
            target.unlink()
    if not (entry["existed"] and entry["backup"] is not None):
        return
    backup: Path = entry["backup"]
    if keep_dir:
        sync_directory_in_place(backup, target)
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    if entry["is_dir"]:
        _assert_no_reparse_entries(backup)
        shutil.copytree(backup, target, symlinks=False)
    else:
        shutil.copy2(backup, target)


def restore_snapshot(records: dict[str, dict[str, Any]]) -> None:
    """Restore previously snapshotted paths and remove newly created artifacts."""
    for entry in records.values():
        _restore_entry(entry)


def detect_primary_seal(kb_home: Path, launcher_home: Path) -> dict[str, Any]:
    """Detect active launcher seal under tri-host precedence: Codex > AGY > Claude."""
    dep = read_json_object(kb_home / "deployment-generation.json")
    man = read_json_object(launcher_home / "bin" / ".sulde-launchers.json")
    dep_codex = bool(
        dep and dep.get("provider") == "codex" and dep.get("status") in ELIGIBLE_DEPLOYMENT_STATES
    )
    runner_val = man.get("scheduler_runner") if man else None
    man_provider = man.get("provider") if man else None
    man_codex = bool(
        man and (
            man_provider == "codex"
            or (
                man_provider not in {"claude", "agy"}
                and (bool(man.get("codex_hook_surface_sha256")) or (isinstance(runner_val, str) and bool(runner_val.strip())))
            )
        )
    )
    if dep_codex or man_codex:
        return {
            "primary_provider": "codex",
            "codex_sealed": True,
            "agy_sealed": False,
            "deployment_active": dep_codex,
            "manifest_codex": man_codex,
            "source_root": (man or {}).get("source_root") or (dep or {}).get("runtime_root"),
            "generation": (man or {}).get("generation") or (dep or {}).get("generation"),
        }
    man_agy = bool(man and man.get("provider") == "agy")
    if man_agy:
        return {
            "primary_provider": "agy",
            "codex_sealed": False,
            "agy_sealed": True,
            "deployment_active": False,
            "manifest_codex": False,
            "source_root": (man or {}).get("source_root"),
            "generation": (man or {}).get("generation"),
        }
    return {
        "primary_provider": None,
        "codex_sealed": False,
        "agy_sealed": False,
        "deployment_active": False,
        "manifest_codex": False,
        "source_root": (man or {}).get("source_root"),
        "generation": (man or {}).get("generation"),
    }


def _resolve_status_python(kb_home: Path) -> str:
    rel = Path("venv/Scripts/python.exe") if os.name == "nt" else Path("venv/bin/python")
    candidate = kb_home / rel
    if not is_reparse_or_symlink(kb_home) and candidate.is_file():
        return str(candidate)
    return sys.executable


_SNAPSHOT_STRIPPED_ENV_KEYS: tuple[str, ...] = (
    "SULDE_RUNTIME_ROOT",
    "SULDE_RUNTIME_GENERATION",
    "SULDE_HOST_SESSION_ID",
    "CODEX_THREAD_ID",
    "CLAUDE_SESSION_ID",
    "ANTIGRAVITY_CONVERSATION_ID",
    "AGY_CONVERSATION_ID",
    "SULDE_WORKSPACE_ROOT",
    "SULDE_HOST_PROVIDER",
    "SULDE_LLM_PROVIDER",
    "SULDE_AGENT_PROVIDER",
)


def refresh_status_snapshot(
    kb_home: Path,
    snapshot_root: Path,
    *,
    environment: dict[str, str] | None = None,
    runner: Any | None = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Fail-soft post-commit refresh of projections/sulde-statusline-v1.json.

    Never enables or mutates Scheduled Tasks, deployment seals, or rollback state.
    Skips cleanly in SULDE_TEST_MODE or when kb.db / sulde-status.py is absent.
    """
    runtime_text = str(snapshot_root)
    attempted = False
    try:
        env = dict(os.environ if environment is None else environment)
        if str(env.get("SULDE_TEST_MODE", "")).strip().lower() in {"1", "true", "yes", "on"}:
            return {"attempted": False, "reason": "test_mode_skipped", "runtime_root": runtime_text}
        resolved_kb = kb_home.expanduser().resolve(strict=False)
        if not (resolved_kb / "kb.db").is_file():
            return {"attempted": False, "reason": "kb_db_missing", "runtime_root": runtime_text}
        script = snapshot_root / "scripts" / "kb" / "sulde-status.py"
        if is_reparse_or_symlink(script) or not script.is_file():
            return {"attempted": False, "reason": "status_script_missing", "runtime_root": runtime_text}
        child_env = {
            **env,
            "SULDE_KB_HOME": str(resolved_kb),
            "SULDE_NOTIFY": "off",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
        }
        for session_key in _SNAPSHOT_STRIPPED_ENV_KEYS:
            child_env.pop(session_key, None)
        cmd = [_resolve_status_python(resolved_kb), "-B", str(script), "--home", str(resolved_kb), "--json"]
        attempted = True
        if runner is not None:
            proc = runner(cmd, env=child_env, timeout=timeout)
        else:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=child_env,
                timeout=timeout,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0,
            )
    except (OSError, RuntimeError, ValueError, TypeError, RecursionError, subprocess.SubprocessError) as error:
        return {
            "attempted": attempted,
            "runtime_root": runtime_text,
            "published": False,
            "error": f"{type(error).__name__}: {error}",
        }
    published = False
    try:
        payload = json.loads(proc.stdout or "")
        published = bool(isinstance(payload, dict) and payload.get("statusline_snapshot_published"))
    except (ValueError, TypeError, RecursionError):
        published = False
    return {
        "attempted": True,
        "runtime_root": runtime_text,
        "returncode": getattr(proc, "returncode", None),
        "published": published,
    }
