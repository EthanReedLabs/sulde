#!/usr/bin/env python3
"""Antigravity (AGY) stdio MCP bridge to Sulde runtime tools/kb-mcp/server.py."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
os.environ.setdefault("SULDE_HOST_PROVIDER", "agy")

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
RUNTIME_ROOT = PLUGIN_ROOT / "runtime"


def _resolve_runtime_root() -> Path:
    if (RUNTIME_ROOT / "tools" / "kb-mcp" / "server.py").is_file():
        return RUNTIME_ROOT
    configured = os.environ.get("SULDE_SOURCE_ROOT")
    if configured:
        candidate = Path(configured).expanduser()
        if (candidate / "tools" / "kb-mcp" / "server.py").is_file():
            return candidate
    if len(PLUGIN_ROOT.parents) >= 4:
        repo_root = PLUGIN_ROOT.parents[3]
        if (repo_root / "tools" / "kb-mcp" / "server.py").is_file():
            return repo_root
    return RUNTIME_ROOT


def main() -> int:
    root = _resolve_runtime_root()
    server = root / "tools" / "kb-mcp" / "server.py"
    existing = os.environ.get("PYTHONPATH", "")
    py_path = f"{root}{os.pathsep}{existing}" if existing else str(root)
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": py_path}
    cmd = [sys.executable, "-B", str(server), *sys.argv[1:]]
    if os.name == "nt":
        return subprocess.run(
            cmd,
            env=env,
            check=False,
            stdin=sys.stdin,
            stdout=sys.stdout,
            stderr=sys.stderr,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
        ).returncode
    os.execve(cmd[0], cmd, env)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
