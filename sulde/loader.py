"""Standard importlib-based cached module loader for Sulde runtime scripts."""

from __future__ import annotations

import os
import sys

sys.dont_write_bytecode = True
if not os.environ.get("PYTHONDONTWRITEBYTECODE"):
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import hashlib
import importlib.util
import json
from pathlib import Path
from types import ModuleType

from sulde.paths import kb_home, launcher_home, sulde_home
from sulde.platform.path_guard import (
    has_symlink_ancestor,
    is_reparse_or_symlink,
    read_bounded_regular_bytes,
    safe_relative_under,
)

_MANIFEST_NAME = ".sulde-launchers.json"
_MAX_MANIFEST_BYTES = 256 * 1024


def _disable_bytecode() -> None:
    sys.dont_write_bytecode = True
    if not os.environ.get("PYTHONDONTWRITEBYTECODE"):
        os.environ["PYTHONDONTWRITEBYTECODE"] = "1"


def repo_root() -> Path:
    """Return the repository or staged plugin root containing ``sulde/``."""
    return Path(__file__).resolve().parent.parent


def _canonical_runtime_dir(raw: str) -> Path | None:
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
        return None
    candidate = Path(raw.strip()).expanduser()
    if not candidate.is_absolute() or ".." in candidate.parts:
        return None
    if has_symlink_ancestor(candidate):
        return None
    try:
        resolved = candidate.resolve(strict=True)
    except OSError:
        return None
    if not resolved.is_dir() or has_symlink_ancestor(resolved):
        return None
    return resolved


def _launcher_manifest_runtime_dir() -> Path | None:
    explicit = os.environ.get("SULDE_LAUNCHER_HOME", "").strip()
    candidates = (
        [Path(explicit).expanduser()]
        if explicit
        else list(dict.fromkeys((launcher_home(kb_home()), sulde_home())))
    )
    for raw_home in candidates:
        if has_symlink_ancestor(raw_home):
            continue
        try:
            home_dir = raw_home.resolve(strict=True)
        except OSError:
            continue
        if not home_dir.is_dir() or has_symlink_ancestor(home_dir):
            continue
        manifest = home_dir / "bin" / _MANIFEST_NAME
        if not manifest.exists() and not is_reparse_or_symlink(manifest):
            continue
        try:
            raw = read_bounded_regular_bytes(
                manifest, limit=_MAX_MANIFEST_BYTES, stop_at=home_dir
            )
            payload = json.loads(raw.decode("utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        source_root = payload.get("source_root")
        if isinstance(source_root, str) and (
            resolved := _canonical_runtime_dir(source_root)
        ) is not None:
            return resolved
    return None


def _contains_runtime_file(root: Path, relative_path: str) -> bool:
    checked = safe_relative_under(relative_path, root)
    return checked is not None and checked[1].is_file()


def runtime_root(relative_path: str | None = None) -> Path:
    """Resolve the Sulde runtime root containing scripts/kb, tools, and hooks."""
    repo = repo_root()
    env_raw = os.environ.get("SULDE_RUNTIME_ROOT", "")
    if relative_path is None:
        if (repo / "scripts" / "kb").is_dir():
            return repo
        if (env_root := _canonical_runtime_dir(env_raw)) is not None:
            return env_root
        if (manifest_root := _launcher_manifest_runtime_dir()) is not None:
            return manifest_root
        raise RuntimeError(
            "Sulde runtime root not found. Set SULDE_RUNTIME_ROOT or install "
            "Sulde plugin/editable checkout."
        )

    if _contains_runtime_file(repo, relative_path):
        return repo
    if (env_root := _canonical_runtime_dir(env_raw)) is not None and _contains_runtime_file(
        env_root, relative_path
    ):
        return env_root
    if (manifest_root := _launcher_manifest_runtime_dir()) is not None and _contains_runtime_file(
        manifest_root, relative_path
    ):
        return manifest_root
    raise RuntimeError(
        f"Sulde runtime script not found: {relative_path}. "
        "Set SULDE_RUNTIME_ROOT or install Sulde plugin/editable checkout."
    )


def load_module(path: Path | str, *, name: str | None = None) -> ModuleType:
    """Load and cache a Python module from *path* via importlib (no runpy)."""
    _disable_bytecode()
    resolved = Path(path).resolve()
    if name:
        if name in sys.modules and sys.modules[name] is None:
            raise ModuleNotFoundError(
                f"import of {name} halted; None in sys.modules", name=name
            )
        existing = sys.modules.get(name)
        if existing is not None and getattr(existing, "__file__", None):
            try:
                if Path(existing.__file__).resolve() == resolved:
                    return existing
            except OSError:
                pass
    digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:12]
    stem = resolved.stem.replace("-", "_")
    mod_name = name or f"_sulde_mod_{stem}_{digest}"
    cached = sys.modules.get(mod_name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(mod_name, resolved)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load Sulde module: {resolved}")
    parent_dir = str(resolved.parent)
    added_parent = parent_dir not in sys.path
    if added_parent:
        sys.path.append(parent_dir)
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(mod_name, None)
        raise
    finally:
        if added_parent and parent_dir in sys.path:
            sys.path.remove(parent_dir)
    return module


def load_runtime_module(relative_path: str, *, name: str | None = None) -> ModuleType:
    """Load a module relative to the resolved Sulde runtime root."""
    _disable_bytecode()
    root = runtime_root(relative_path)
    checked = safe_relative_under(relative_path, root)
    target = checked[1] if checked is not None else (root / relative_path)
    return load_module(target, name=name)
