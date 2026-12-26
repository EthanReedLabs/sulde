"""Git staged/tracked artifact hygiene and read-only workspace capacity checks."""

from __future__ import annotations

from fnmatch import fnmatch
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any

from sulde.hygiene import Finding, HygieneConfig, config_from_mapping


def git_paths(root: Path, *, staged: bool) -> list[str]:
    prefix = ["git", "--no-pager", "--no-lazy-fetch", "--no-optional-locks", "-c", "core.fsmonitor="]
    cmd = prefix + (["diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z"] if staged else ["ls-files", "-z"])
    proc = subprocess.run(cmd, cwd=root, env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"}, capture_output=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.decode("utf-8", errors="replace").strip() or "git command failed")
    return [raw.decode("utf-8", errors="replace") for raw in proc.stdout.split(b"\0") if raw]


def _file_size_bytes(root: Path, rel_path: str, *, staged: bool) -> int | None:
    if staged:
        proc = subprocess.run(
            ["git", "--no-pager", "--no-lazy-fetch", "--no-optional-locks", "-c", "core.fsmonitor=", "cat-file", "-s", f":{rel_path}"],
            cwd=root, env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"}, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
        )
        return int(proc.stdout.strip()) if proc.returncode == 0 and proc.stdout.strip().isdigit() else None
    target = root / rel_path
    try:
        return target.lstat().st_size if target.exists() and not target.is_symlink() else None
    except OSError:
        return None


def _dir_size_bounded(target: Path, limit_bytes: int, deadline: float) -> int:
    total, stack = 0, [target]
    while stack and total <= limit_bytes and time.monotonic() < deadline:
        try:
            entries = list(os.scandir(stack.pop()))
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    stack.append(Path(entry.path))
                else:
                    total += entry.stat(follow_symlinks=False).st_size
                    if total > limit_bytes:
                        return total
            except OSError:
                continue
    return total


def measure_workspace_bloat(root: Path, config: HygieneConfig | dict[str, Any] | None = None) -> list[Finding]:
    """Read-only bounded size inspection of local workspace/worktree dirs; never deletes anything."""
    cfg = config if isinstance(config, HygieneConfig) else config_from_mapping(config)
    limit_bytes = cfg.max_workspace_mb * 1024 * 1024
    findings: list[Finding] = []
    for rel_dir in cfg.workspace_bloat_dirs:
        target = root / rel_dir
        if not target.is_dir() or target.is_symlink():
            continue
        total = _dir_size_bounded(target, limit_bytes, time.monotonic() + 1.0)
        if total > limit_bytes:
            mb = max(1, (total + 1048575) // 1048576)
            findings.append(Finding("repo", "workspace_bloat", rel_dir, "<dir>", mb, cfg.max_workspace_mb, f"{rel_dir} uses ~{mb} MiB (threshold {cfg.max_workspace_mb} MiB); inspect and archive or prune old artifacts", severity="warning"))
    return findings


def scan_repo_hygiene(root: Path, config: HygieneConfig | dict[str, Any] | None = None, *, staged: bool = False, files: list[str] | None = None) -> list[Finding]:
    """Check staged or tracked repository files for pollution plus workspace bloat warnings."""
    cfg = config if isinstance(config, HygieneConfig) else config_from_mapping(config)
    root_res = root.resolve()
    paths = list(files) if files is not None else git_paths(root_res, staged=staged)
    forbidden = tuple(ext.lower() for ext in cfg.forbidden_extensions)
    dir_regexes = [re.compile(pat, re.IGNORECASE) for pat in cfg.suspicious_dir_patterns]
    max_json_bytes, mode, findings = cfg.max_staged_json_kb * 1024, ("staged" if staged else "tracked"), []

    for rel in sorted(set(paths)):
        norm, lower = rel.replace("\\", "/"), rel.replace("\\", "/").lower()
        if any(lower.endswith(ext) for ext in forbidden):
            ext = Path(norm).suffix.lower()
            findings.append(Finding("repo", "forbidden_extension", norm, ext, 1, 0, f"Forbidden artifact extension '{ext}' in {mode} file: {norm}"))
        if lower.endswith(".json") and not any(fnmatch(norm, pat) or norm == pat for pat in cfg.allowed_large_json):
            size = _file_size_bytes(root_res, norm, staged=staged)
            if size is not None and size > max_json_bytes:
                kb = (size + 1023) // 1024
                findings.append(Finding("repo", "oversized_json", norm, ".json", kb, cfg.max_staged_json_kb, f"Oversized JSON artifact ({kb} KiB > {cfg.max_staged_json_kb} KiB): {norm}"))
        for rx in dir_regexes:
            if rx.search(norm):
                findings.append(Finding("repo", "suspicious_evidence_dir", norm, rx.pattern, 1, 0, f"Suspicious dated campaign/evidence path in Git: {norm}"))
                break
    findings.extend(measure_workspace_bloat(root_res, cfg))
    return findings
