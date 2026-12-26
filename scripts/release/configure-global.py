#!/usr/bin/env python3
"""Release wrapper for global configuration, sealed snapshots, and atomic rollback."""

from __future__ import annotations

import os
import sys

sys.dont_write_bytecode = True
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")

import argparse
import json
from pathlib import Path
import re
import subprocess
import sysconfig
from typing import Sequence

REPO_ROOT = Path(__file__).resolve().parents[2]

from sulde.loader import load_module

try:
    from sulde.advisory.sealed_rollback import (
        SealedRollbackError,
        rollback_to_snapshot,
        snapshot_previous_release,
    )
except ModuleNotFoundError:
    _sr = load_module(REPO_ROOT / "sulde" / "advisory" / "sealed_rollback.py", name="sulde_release_sealed_rollback")
    SealedRollbackError = _sr.SealedRollbackError
    rollback_to_snapshot = _sr.rollback_to_snapshot
    snapshot_previous_release = _sr.snapshot_previous_release

from sulde.paths import sulde_home as default_sulde_home
from sulde.platform.path_guard import has_symlink_ancestor, is_reparse_or_symlink

_FORWARD_FLAGS = frozenset({"--install", "--check", "--uninstall", "--task-dispatch", "--check-templates"})


_LEADING_INT_RE = re.compile(r"^(\d+)")
_INT_TOKEN_RE = re.compile(r"\d+")


def _version_key(path: Path) -> tuple[tuple[int, ...], tuple[int, ...], str]:
    core, _, build = path.name.partition("+")
    core_nums = tuple(
        int(match.group(1)) if (match := _LEADING_INT_RE.match(piece)) else 0
        for piece in core.split(".")
    )
    build_nums = tuple(int(tok) for tok in _INT_TOKEN_RE.findall(build))
    return (core_nums, build_nums, path.name)


def _newest_dir(parent: Path) -> Path | None:
    if not parent.is_dir() or is_reparse_or_symlink(parent):
        return None
    dirs = [p for p in sorted(parent.iterdir(), key=_version_key, reverse=True) if p.is_dir() and not is_reparse_or_symlink(p)]
    return dirs[0] if dirs else None


def _read_json_dict(path: Path) -> dict[str, object] | None:
    if not path.is_file() or is_reparse_or_symlink(path):
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def discover_default_targets(sulde_home: Path) -> dict[str, Path | None]:
    """Auto-resolve canonical default paths for the four Sulde release targets."""
    home = Path.home()
    purelib = sysconfig.get_paths().get("purelib") or ""
    py_site = (Path(purelib) / "sulde") if purelib else None
    py_site = py_site if (py_site is not None and py_site.is_dir() and not is_reparse_or_symlink(py_site)) else None

    codex_root: Path | None = None
    dep = _read_json_dict(sulde_home / "data" / "kb" / "deployment-generation.json")
    if dep and isinstance(dep.get("installed_plugin"), str):
        cand = Path(str(dep["installed_plugin"])).expanduser()
        if cand.is_dir() and not is_reparse_or_symlink(cand):
            codex_root = cand
    if codex_root is None:
        codex_root = _newest_dir(home / ".codex" / "plugins" / "cache" / "sulde-local" / "sulde")

    claude_root: Path | None = None
    inst = _read_json_dict(home / ".claude" / "plugins" / "installed_plugins.json")
    if inst:
        plugins = inst.get("plugins")
        entry = plugins.get("sulde-cc@sulde") if isinstance(plugins, dict) else inst.get("sulde-cc@sulde")
        first = entry[0] if isinstance(entry, list) and entry else entry
        if isinstance(first, dict) and isinstance(first.get("installPath"), str):
            cand = Path(str(first["installPath"])).expanduser()
            if cand.is_dir() and not is_reparse_or_symlink(cand):
                claude_root = cand
    if claude_root is None:
        claude_root = _newest_dir(home / ".claude" / "plugins" / "cache" / "sulde" / "sulde-cc")

    agy_cand = home / ".gemini" / "config" / "plugins" / "sulde"
    agy_root = agy_cand if (agy_cand.is_dir() and not is_reparse_or_symlink(agy_cand)) else None
    return {
        "python_site": py_site,
        "codex_plugin": codex_root,
        "claude_plugin": claude_root,
        "agy_plugin": agy_root,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="configure-global.py",
        description=(
            "Sealed release snapshot/rollback CLI (sulde-sealed-snapshot-v1). "
            "Other flags (--install, --check, --uninstall, --task-dispatch, "
            "--check-templates) are forwarded to scripts/kb/configure-global.py."
        ),
    )
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--snapshot-prev", action="store_true", help="Seal a pre-upgrade snapshot of targets and host-features.json.")
    action.add_argument("--rollback", action="store_true", help="Verify snapshot integrity and atomically roll back targets and host-features.json.")
    parser.add_argument("--snapshot-dir", type=Path, default=None, help="Snapshot archive root (default: <sulde-home>/rollback-snapshots).")
    parser.add_argument("--snapshot-id", type=str, default=None, help="Explicit snapshot ID for --rollback (defaults to LATEST.json).")
    parser.add_argument("--sulde-home", type=Path, default=None, help="Override Sulde home containing host-features.json.")
    parser.add_argument("--python-site-root", type=Path, default=None, help="Override python_site target directory.")
    parser.add_argument("--codex-plugin-root", type=Path, default=None, help="Override codex_plugin target directory.")
    parser.add_argument("--claude-plugin-root", type=Path, default=None, help="Override claude_plugin target directory.")
    parser.add_argument("--agy-plugin-root", type=Path, default=None, help="Override agy_plugin target directory.")
    parser.add_argument("--label", type=str, default=None, help="Optional snapshot label slug for --snapshot-prev.")
    parser.add_argument("--dry-run", action="store_true", help="Verify snapshot and print planned rollback without writing.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON receipt to stdout.")
    return parser


def _extract_flag_value(argv: Sequence[str], flag: str) -> str | None:
    prefix = f"{flag}="
    found: str | None = None
    idx = 0
    while idx < len(argv):
        tok = argv[idx]
        if tok == flag:
            if idx + 1 < len(argv):
                found = argv[idx + 1]
                idx += 2
                continue
        elif tok.startswith(prefix):
            found = tok[len(prefix) :]
        idx += 1
    return found


def _resolve_forwarded_plugin_root(argv: Sequence[str], env: dict[str, str]) -> Path | None:
    if env.get("SULDE_PLUGIN_ROOT"):
        return None
    if any(tok in {"--check-templates", "--source-root"} or tok.startswith("--source-root=") for tok in argv):
        return None
    kb_arg = _extract_flag_value(argv, "--kb-home")
    sulde_arg = _extract_flag_value(argv, "--sulde-home")
    if env.get("SULDE_TEST_MODE", "").strip().lower() in {"1", "true", "yes", "on"} and not kb_arg and not sulde_arg:
        return None
    if kb_arg:
        dep_path = Path(kb_arg).expanduser() / "deployment-generation.json"
    elif sulde_arg:
        dep_path = Path(sulde_arg).expanduser() / "data" / "kb" / "deployment-generation.json"
    elif env.get("SULDE_KB_HOME"):
        dep_path = Path(env["SULDE_KB_HOME"]).expanduser() / "deployment-generation.json"
    elif env.get("SULDE_HOME"):
        dep_path = Path(env["SULDE_HOME"]).expanduser() / "data" / "kb" / "deployment-generation.json"
    else:
        dep_path = default_sulde_home() / "data" / "kb" / "deployment-generation.json"
    dep = _read_json_dict(dep_path)
    raw_rt = dep.get("runtime_root") if dep else None
    if not isinstance(raw_rt, str) or not raw_rt.strip():
        return None
    rt = Path(raw_rt.strip()).expanduser()
    if not rt.is_dir() or is_reparse_or_symlink(rt) or has_symlink_ancestor(rt):
        return None
    if not ((rt / "templates/global/_shared-core.md").is_file() and (rt / "knowledge/INDEX.md").is_file()):
        return None
    return rt


def _forward_to_kb_configure(argv: Sequence[str]) -> int:
    kb_script = REPO_ROOT / "scripts" / "kb" / "configure-global.py"
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    plugin_root = _resolve_forwarded_plugin_root(argv, env)
    if plugin_root is not None:
        env["SULDE_PLUGIN_ROOT"] = str(plugin_root)
    proc = subprocess.run([sys.executable, "-B", str(kb_script), *argv], env=env, check=False)
    return int(proc.returncode)


def _collect_targets(args: argparse.Namespace, home: Path) -> dict[str, Path | None]:
    explicit = {
        "python_site": args.python_site_root,
        "codex_plugin": args.codex_plugin_root,
        "claude_plugin": args.claude_plugin_root,
        "agy_plugin": args.agy_plugin_root,
    }
    if args.rollback:
        return {k: v for k, v in explicit.items() if v is not None}
    if any(v is not None for v in explicit.values()):
        return explicit
    return discover_default_targets(home)


def main(argv: Sequence[str] | None = None) -> int:
    sys.dont_write_bytecode = True
    os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if any(tok in _FORWARD_FLAGS or tok.startswith("--task-dispatch=") for tok in raw_argv):
        if not any(tok in {"--snapshot-prev", "--rollback"} for tok in raw_argv):
            return _forward_to_kb_configure(raw_argv)

    args = _build_parser().parse_args(raw_argv)
    home = args.sulde_home.expanduser() if args.sulde_home is not None else default_sulde_home()
    snap_dir = args.snapshot_dir.expanduser() if args.snapshot_dir is not None else (home / "rollback-snapshots")
    targets = _collect_targets(args, home)
    try:
        if args.snapshot_prev:
            if args.dry_run:
                raise SealedRollbackError("--dry-run is only supported with --rollback")
            result = snapshot_previous_release(snap_dir, targets, home, label=args.label)
        else:
            result = rollback_to_snapshot(
                snap_dir,
                snapshot_id=args.snapshot_id,
                targets=targets or None,
                sulde_home=home if args.sulde_home is not None else None,
                dry_run=args.dry_run,
            )
    except (SealedRollbackError, OSError, ValueError) as exc:
        print(f"configure-global: {exc}", file=sys.stderr)
        return 1

    if args.as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(f"configure-global: {result.get('status', 'sealed')} snapshot_id={result.get('snapshot_id')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
