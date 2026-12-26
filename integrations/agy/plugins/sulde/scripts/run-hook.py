#!/usr/bin/env python3
"""Antigravity (AGY) plugin hook entrypoint delegating to runtime agy_adapter."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
os.environ.setdefault("SULDE_HOST_PROVIDER", "agy")

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
RUNTIME_ROOT = PLUGIN_ROOT / "runtime"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _resolve_runtime_root() -> Path:
    if (RUNTIME_ROOT / "hooks" / "lib" / "agy_adapter.py").is_file():
        return RUNTIME_ROOT
    configured = os.environ.get("SULDE_SOURCE_ROOT")
    if configured:
        candidate = Path(configured).expanduser()
        if (candidate / "hooks" / "lib" / "agy_adapter.py").is_file():
            return candidate
    if len(PLUGIN_ROOT.parents) >= 4:
        repo_root = PLUGIN_ROOT.parents[3]
        if (repo_root / "hooks" / "lib" / "agy_adapter.py").is_file():
            return repo_root
    return RUNTIME_ROOT


def _resolve_generation_binding(adapter: Path) -> tuple[str, str]:
    """Read validated AGY delivery generation seal and loaded adapter digest (fail-soft)."""
    seal_path = PLUGIN_ROOT / ".antigravity-plugin" / "generation.json"
    try:
        if (
            seal_path.is_symlink()
            or not seal_path.is_file()
            or adapter.is_symlink()
            or not adapter.is_file()
        ):
            return "", ""
        payload = json.loads(seal_path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            return "", ""
        version = payload.get("plugin_version")
        tree_sha = payload.get("runtime_tree_sha256")
        generation = payload.get("generation")
        if (
            payload.get("schema") != "sulde-delivery-generation-v1"
            or payload.get("schema_version") != 1
            or payload.get("provider") != "agy"
            or not isinstance(version, str)
            or not version
            or not isinstance(tree_sha, str)
            or _SHA256_RE.fullmatch(tree_sha) is None
            or generation != f"{version}:{tree_sha}"
        ):
            return "", ""
        loaded_digest = hashlib.sha256(adapter.read_bytes()).hexdigest()
        return loaded_digest, generation
    except (OSError, UnicodeError, ValueError, TypeError):
        return "", ""


def main() -> int:
    root = _resolve_runtime_root()
    adapter = root / "hooks" / "lib" / "agy_adapter.py"
    existing = os.environ.get("PYTHONPATH", "")
    py_path = os.pathsep.join(
        p for p in (str(root), str(root / "hooks" / "lib"), str(root / "scripts" / "kb"), existing) if p
    )
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": py_path}
    loaded_gen, artifact_gen = _resolve_generation_binding(adapter)
    if loaded_gen and artifact_gen:
        env["SULDE_LOADED_MODULE_GENERATION"] = loaded_gen
        env["SULDE_ARTIFACT_GENERATION"] = artifact_gen
    else:
        env.pop("SULDE_LOADED_MODULE_GENERATION", None)
        env.pop("SULDE_ARTIFACT_GENERATION", None)
    cmd = [sys.executable, "-B", str(adapter), *sys.argv[1:]]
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
