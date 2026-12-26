#!/usr/bin/env python3
"""Official transactional installer for Sulde's native Antigravity (AGY) plugin.

Models and verifies dual-root parity between the immutable staged artifact
``<artifact_root>/runtime`` and the AGY-installed
``<HOME>/.gemini/config/plugins/sulde/runtime`` across three cryptographic
digests (``runtime_tree_sha256``, ``runtime_sha256``, ``contract_sha256``),
snapshots existing AGY plugin state (excluding ``settings.json``) for full
atomic rollback on failure, and never writes ``deployment-generation.json``.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[2]
try:
    from sulde.loader import load_module as _load_module
    from sulde.platform.path_guard import has_symlink_ancestor
except ModuleNotFoundError:
    _boot_spec = importlib.util.spec_from_file_location(
        "_sulde_install_agy_bootstrap", ROOT / "scripts" / "kb" / "sulde_paths.py"
    )
    if _boot_spec is None or _boot_spec.loader is None:
        raise
    _boot_mod = importlib.util.module_from_spec(_boot_spec)
    sys.modules[_boot_spec.name] = _boot_mod
    _boot_spec.loader.exec_module(_boot_mod)
    from sulde.loader import load_module as _load_module
    from sulde.platform.path_guard import has_symlink_ancestor

host_capabilities = _load_module(ROOT / "scripts" / "kb" / "host_capabilities.py", name="host_capabilities")
launcher_contract = _load_module(ROOT / "scripts" / "kb" / "launcher_contract.py", name="launcher_contract")
common = _load_module(ROOT / "scripts" / "release" / "plugin_install_common.py", name="plugin_install_common")
stage_plugin = _load_module(ROOT / "scripts" / "release" / "stage_plugin.py", name="stage_plugin")
sulde_paths = _load_module(ROOT / "scripts" / "kb" / "sulde_paths.py", name="sulde_paths")
dispatch_toggle = _load_module(ROOT / "sulde" / "advisory" / "dispatch_toggle.py", name="dispatch_toggle")

Runner = Callable[..., subprocess.CompletedProcess[str]]

_WIN_IN_USE_MARKERS = (
    "winerror 32",
    "os error 32",
    "being used by another process",
    "另一个程序正在使用此文件",
    "ebusy",
    "sharing violation",
)


class AgyInstallError(RuntimeError):
    """Raised when AGY plugin installation or dual-root verification fails."""


def _is_windows_in_use_error(detail: str) -> bool:
    lowered = detail.lower()
    return any(marker in lowered for marker in _WIN_IN_USE_MARKERS)


def _run_agy_install_step(
    exe: str,
    staged_plugin: Path,
    installed_plugin: Path,
    backup: dict[str, dict[str, Any]],
    *,
    platform: str,
    target_home: Path,
    env: dict[str, str],
    runner: Runner,
) -> str:
    proc = runner([exe, "plugin", "install", str(staged_plugin)], env=env)
    if proc.returncode == 0:
        return "agy_cli"
    detail = (proc.stderr or proc.stdout).strip()
    combined = f"{proc.stderr or ''}\n{proc.stdout or ''}"
    plugin_entry = backup.get("plugin") or {}
    can_sync_in_place = (
        platform == "windows"
        and bool(plugin_entry.get("existed"))
        and bool(plugin_entry.get("is_dir"))
        and _is_windows_in_use_error(combined)
        and installed_plugin.is_dir()
        and not has_symlink_ancestor(installed_plugin, stop_at=target_home)
    )
    if can_sync_in_place:
        common.sync_directory_in_place(staged_plugin, installed_plugin)
        return "in_place_sync"
    raise AgyInstallError(f"agy plugin install failed (exit {proc.returncode}): {detail}")


def _default_runner(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    timeout: float = 60.0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        cwd=str(cwd) if cwd else None,
        timeout=timeout,
        check=False,
    )


def _effective_home(env: dict[str, str]) -> Path:
    raw = env.get("HOME") or env.get("USERPROFILE")
    return Path(raw).expanduser().resolve() if raw else Path.home().resolve()


def _assert_test_isolation(target_home: Path, env: dict[str, str]) -> None:
    if env.get("SULDE_TEST_MODE", "").strip().lower() not in {"1", "true", "yes", "on"}:
        return
    real_home = Path.home().resolve()
    if target_home.resolve() == real_home and not (env.get("HOME") or env.get("USERPROFILE")):
        raise AgyInstallError(f"SULDE_TEST_MODE=1 refuses writing under real user home: {target_home}")


def _verify_dual_root_parity(staged_plugin: Path, installed_plugin: Path) -> dict[str, str]:
    staged_runtime = staged_plugin / "runtime"
    installed_runtime = installed_plugin / "runtime"
    if not staged_runtime.is_dir() or not installed_runtime.is_dir():
        raise AgyInstallError("dual-root runtime directory missing after install")

    staged_val = host_capabilities.validate_artifact(staged_plugin, provider="agy")
    installed_val = host_capabilities.validate_artifact(installed_plugin, provider="agy")

    staged_tree = common.tree_digest(staged_runtime)
    installed_tree = common.tree_digest(installed_runtime)
    if staged_tree != installed_tree:
        raise AgyInstallError(
            f"dual-root runtime_tree_sha256 mismatch: staged={staged_tree} installed={installed_tree}"
        )
    if staged_val["runtime_sha256"] != installed_val["runtime_sha256"]:
        raise AgyInstallError("dual-root runtime_sha256 mismatch after install")
    if staged_val["contract_sha256"] != installed_val["contract_sha256"]:
        raise AgyInstallError("dual-root contract_sha256 mismatch after install")
    return {
        "runtime_tree_sha256": installed_tree,
        "runtime_sha256": str(installed_val["runtime_sha256"]),
        "contract_sha256": str(installed_val["contract_sha256"]),
    }


def _sync_installed_launchers(
    kb_home: Path,
    staged_runtime: Path,
    *,
    dry_run: bool,
    env: dict[str, str],
) -> dict[str, Any]:
    lhome = sulde_paths.launcher_home(kb_home)
    seal = common.detect_primary_seal(kb_home, lhome)
    if seal["codex_sealed"]:
        verification = launcher_contract.verify_installation(
            kb_home,
            expected_source_root=Path(seal["source_root"]) if seal["source_root"] else None,
            environment=env,
        )
        if not verification.get("healthy"):
            raise AgyInstallError(
                "existing Codex launcher seal is unhealthy; repair Codex seal before installing AGY"
            )
        return {
            "action": "reused_codex_sealed",
            "primary_provider": "codex",
            "source_root": seal["source_root"],
            "generation": seal["generation"],
        }
    if dry_run:
        return {
            "action": "would_install_agy_sealed",
            "primary_provider": "agy",
            "source_root": str(staged_runtime),
        }
    manifest = launcher_contract.install_launchers(
        kb_home,
        staged_runtime,
        environment=env,
    )
    return {
        "action": "installed_agy_sealed",
        "primary_provider": "agy",
        "source_root": str(staged_runtime),
        "generation": manifest.get("generation"),
    }


def _snapshot_runtime_root(
    kb_home: Path,
    launcher_plan: dict[str, Any],
    fallback_runtime: Path,
) -> Path:
    if launcher_plan.get("action") == "skipped":
        return fallback_runtime
    if launcher_plan.get("primary_provider") == "codex" and launcher_plan.get("source_root"):
        return Path(str(launcher_plan["source_root"]))
    return fallback_runtime


def install_agy(
    *,
    artifact_root: Path | None = None,
    platform: str | None = None,
    kb_home: Path | None = None,
    agy_exe: str | None = None,
    dry_run: bool = False,
    skip_launchers: bool = False,
    task_dispatch: str = "auto",
    environment: dict[str, str] | None = None,
    runner: Runner = _default_runner,
    source_root: Path = ROOT,
) -> dict[str, Any]:
    """Install Sulde's native AGY plugin with transactional rollback and dual-root checks."""
    env = dict(os.environ if environment is None else environment)
    target_home = _effective_home(env)
    _assert_test_isolation(target_home, env)

    resolved_platform = platform or ("windows" if os.name == "nt" else "posix")
    resolved_kb = (kb_home or sulde_paths.kb_home()).expanduser().resolve()
    effective_sulde_home = (
        Path(env["SULDE_HOME"]).expanduser().resolve()
        if env.get("SULDE_HOME")
        else target_home / ".sulde"
    )
    dispatch_enabled = dispatch_toggle.resolve_staging_dispatch(
        "agy", task_dispatch, sulde_home=effective_sulde_home, env=env
    )
    gemini_cfg = target_home / ".gemini" / "config"
    installed_plugin = gemini_cfg / "plugins" / "sulde"

    if has_symlink_ancestor(installed_plugin, stop_at=target_home):
        raise AgyInstallError(f"refusing symlink or reparse AGY plugin path: {installed_plugin}")

    if artifact_root is None:
        staged_base = Path(tempfile.mkdtemp(prefix="sulde-agy-stage-"))
        stage_plugin.stage_agy(
            source_root,
            staged_base,
            resolved_platform,
            quiet=True,
            task_dispatch=dispatch_enabled,
            sulde_home=effective_sulde_home,
        )
        staged_plugin = staged_base / "plugins" / "sulde"
    else:
        resolved_artifact = artifact_root.expanduser().resolve()
        staged_plugin = (
            resolved_artifact / "plugins" / "sulde"
            if (resolved_artifact / "plugins" / "sulde" / "plugin.json").is_file()
            else resolved_artifact
        )
        if not (staged_plugin / "plugin.json").is_file():
            stage_plugin.stage_agy(
                source_root,
                resolved_artifact,
                resolved_platform,
                quiet=True,
                task_dispatch=dispatch_enabled,
                sulde_home=effective_sulde_home,
            )
            staged_plugin = resolved_artifact / "plugins" / "sulde"

    pre_val = host_capabilities.validate_artifact(staged_plugin, provider="agy")
    if dry_run:
        launcher_plan = (
            {"action": "skipped"}
            if skip_launchers
            else _sync_installed_launchers(resolved_kb, staged_plugin / "runtime", dry_run=True, env=env)
        )
        return {
            "status": "dry_run",
            "provider": "agy",
            "task_dispatch_enabled": dispatch_enabled,
            "staged_plugin": str(staged_plugin),
            "installed_plugin": str(installed_plugin),
            "runtime_sha256": pre_val["runtime_sha256"],
            "contract_sha256": pre_val["contract_sha256"],
            "launcher_plan": launcher_plan,
        }

    exe = agy_exe or env.get("SULDE_AGY_EXE") or shutil.which("agy")
    if not exe:
        raise AgyInstallError("agy executable not found; install Antigravity CLI or set SULDE_AGY_EXE")

    snapshot_targets = {
        "plugin": installed_plugin,
        "import_manifest": gemini_cfg / "import_manifest.json",
        "config": gemini_cfg / "config.json",
    }
    with tempfile.TemporaryDirectory(prefix="sulde-agy-rollback-") as rollback_tmp:
        working_plugin = staged_plugin
        counts = dispatch_toggle.inspect_plugin_dispatch_skills(staged_plugin)
        needs_sync = (not dispatch_enabled and bool(counts["active_dispatch_skills"])) or (
            dispatch_enabled and bool(counts["parked_dispatch_skills"])
        )
        if needs_sync:
            working_plugin = Path(rollback_tmp) / "working-plugin"
            shutil.copytree(staged_plugin, working_plugin)
            dispatch_toggle.sync_plugin_dispatch_skills(working_plugin, enabled=dispatch_enabled)
            host_capabilities.validate_artifact(working_plugin, provider="agy")
        backup_dir = Path(rollback_tmp) / "backup"
        backup_dir.mkdir()
        backup = common.snapshot_paths(snapshot_targets, backup_dir)
        try:
            install_mode = _run_agy_install_step(
                exe,
                working_plugin,
                installed_plugin,
                backup,
                platform=resolved_platform,
                target_home=target_home,
                env=env,
                runner=runner,
            )
            digests = _verify_dual_root_parity(working_plugin, installed_plugin)
            launcher_plan = (
                {"action": "skipped"}
                if skip_launchers
                else _sync_installed_launchers(
                    resolved_kb, staged_plugin / "runtime", dry_run=False, env=env
                )
            )
            result = {
                "status": "installed",
                "install_mode": install_mode,
                "provider": "agy",
                "task_dispatch_enabled": dispatch_enabled,
                "staged_plugin": str(staged_plugin),
                "installed_plugin": str(installed_plugin),
                **digests,
                "launcher_plan": launcher_plan,
            }
        except BaseException:
            common.restore_snapshot(backup)
            raise
    snapshot_root = _snapshot_runtime_root(resolved_kb, launcher_plan, installed_plugin / "runtime")
    result["snapshot_refresh"] = common.refresh_status_snapshot(resolved_kb, snapshot_root, environment=env)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifact-root", type=Path)
    parser.add_argument("--platform", choices=("posix", "windows"))
    parser.add_argument("--kb-home", type=Path)
    parser.add_argument("--agy-exe")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--skip-launchers", action="store_true")
    parser.add_argument("--task-dispatch", choices=("auto", "on", "off"), default="auto")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = install_agy(
            artifact_root=args.artifact_root,
            platform=args.platform,
            kb_home=args.kb_home,
            agy_exe=args.agy_exe,
            dry_run=args.dry_run,
            skip_launchers=args.skip_launchers,
            task_dispatch=args.task_dispatch,
        )
    except (AgyInstallError, ValueError, OSError) as error:
        print(f"install_agy_plugin: FAIL: {error}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(f"Sulde AGY plugin {result['status']}: {result['installed_plugin']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
