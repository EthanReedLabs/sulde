"""Immutable Codex Hook registration, separate from the changing content tree.

Pure artifact contract; this module neither installs nor grants native trust.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import stat

NAME = "sulde-hooks"
SELECTOR = NAME + "@sulde-local"
VERSION = "1.0.0"
BINDING = ".codex-plugin/hook-package.json"
SURFACE = ".codex-plugin/hook-surface.json"
SCHEMA = "sulde-fixed-hook-package-v1"
FILES = {".codex-plugin/plugin.json", "hooks/hooks.json"}


def digest(root: Path) -> str:
    if root.is_symlink() or not root.is_dir():
        raise ValueError("fixed Hook package root must be a real directory")
    paths = sorted(root.rglob("*"))
    for path in paths:
        info = path.lstat()
        relative = path.relative_to(root).as_posix()
        if not ((stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and relative in FILES)
                or (stat.S_ISDIR(info.st_mode) and relative in {".codex-plugin", "hooks"})):
            raise ValueError("fixed Hook package contains an unexpected entry")
    files = [p for p in paths if p.is_file()]
    if {p.relative_to(root).as_posix() for p in files} != FILES:
        raise ValueError("fixed Hook package must contain only its manifest and declarations")
    sha = hashlib.sha256()
    for path in files:
        relative = path.relative_to(root).as_posix().encode()
        sha.update(len(relative).to_bytes(8, "big"))
        sha.update(relative)
        sha.update(path.read_bytes())
    return sha.hexdigest()


def hook_config(content: Path) -> Path:
    """Artifact identity path; presence alone never proves valid registration."""
    return content / (SURFACE if (content / BINDING).exists() else "hooks/hooks.json")


def read_binding(content: Path) -> dict | None:
    path = content / BINDING
    if not path.exists() and not path.is_symlink():
        return None
    if path.is_symlink():
        raise ValueError("fixed Hook binding cannot be a symlink")
    value = json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(value, dict) or set(value) != {"schema", "plugin_id", "version", "tree_sha256", "surface_sha256"}
            or value["schema"] != SCHEMA or value["plugin_id"] != SELECTOR or value["version"] != VERSION
            or any(not re.fullmatch(r"[0-9a-f]{64}", str(value[k])) for k in ("tree_sha256", "surface_sha256"))):
        raise ValueError("fixed Hook package binding is invalid")
    surface = content / SURFACE
    if surface.is_symlink() or hashlib.sha256(surface.read_bytes()).hexdigest() != value["surface_sha256"]:
        raise ValueError("fixed Hook declaration surface drifted")
    descriptor = json.loads((content / ".codex-plugin/plugin.json").read_text(encoding="utf-8"))
    if "hooks" in descriptor or (content / "hooks/hooks.json").exists() or (content / "hooks.json").exists():
        raise ValueError("content plugin still declares Hooks alongside the fixed package")
    return value


def validate(root: Path, binding: dict) -> Path:
    if digest(root) != binding["tree_sha256"]:
        raise ValueError("fixed Hook package bytes differ from the artifact binding")
    manifest = json.loads((root / ".codex-plugin/plugin.json").read_text(encoding="utf-8"))
    if (manifest.get("name") != NAME or manifest.get("version") != binding["version"]
            or manifest.get("hooks") != "./hooks/hooks.json"
            or any(key in manifest for key in ("skills", "mcpServers", "agents"))):
        raise ValueError("fixed Hook package manifest differs")
    if hashlib.sha256((root / "hooks/hooks.json").read_bytes()).hexdigest() != binding["surface_sha256"]:
        raise ValueError("fixed Hook package declarations differ")
    return root


def installed_root(codex_home: Path, binding: dict) -> Path:
    return codex_home.resolve() / "plugins/cache/sulde-local" / NAME / binding["version"]
