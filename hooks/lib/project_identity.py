"""Shared project display name for memory capture and recall, never authority."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
from typing import Any


def project_name(cwd: Any) -> str:
    """Use the common repository's name when observable; retain legacy fallback.

    This is not a global project ID. In particular, a historical ``api`` label
    cannot be assigned to a repository without separate source evidence.
    """
    if not isinstance(cwd, (str, Path)) or not str(cwd).strip():
        return "unknown"
    path = Path(cwd)
    fallback = path.name or "unknown"
    try:
        path = path.expanduser().resolve()
        if not path.is_dir() or not any((parent / ".git").exists() for parent in (path, *path.parents)):
            return fallback
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0",
                   GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        result = subprocess.run(
            ["git", "--no-optional-locks", "-c", "core.fsmonitor=", "-C", str(path),
             "rev-parse", "--path-format=absolute", "--git-common-dir", "--show-toplevel"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=.3, check=False, env=env,
        )
        lines = result.stdout.splitlines()
        if result.returncode or len(lines) != 2:
            return fallback
        common, workspace = map(Path, lines)
        if not common.is_absolute() or not workspace.is_absolute() or not common.is_dir():
            return fallback
        workspace = workspace.resolve()
        path.relative_to(workspace)
        # Worktrees share <repository>/.git. A submodule/separate Git directory
        # has a different layout: its own worktree root is the display name.
        return (common.parent.name if common.name == ".git" else workspace.name) or fallback
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
        return fallback
