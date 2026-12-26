#!/usr/bin/env python3
"""Project advisory-v1 installation, scheduler, and host Hook delivery readiness."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any, Callable

from claude_statusline import _is_installed_claude_runtime
from host_capabilities import readiness_projection


SCHEMA = "sulde-operational-readiness-v1"
DEPLOYMENT_GENERATION_NAME = "deployment-generation.json"
RUNTIME_OWNER_NAME = "runtime-owner.json"
WINDOWS_SCHEDULER = "windows-task-scheduler"
WINDOWS_SCHEDULER_AUTHORITY = "windows_task_scheduler_truth"
LAUNCHD_SCHEDULER_AUTHORITY = "launchctl_list_process_truth"
WINDOWS_TASK_OK_RESULTS = frozenset({0, 267008, 267009, 267011})
_WINDOWS_TASK_QUERY = (
    "$ErrorActionPreference = 'Stop'; Set-StrictMode -Version Latest; "
    "[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); "
    "try { "
    "$svc = New-Object -ComObject Schedule.Service; $svc.Connect(); "
    "$st = @{ 0='Unknown'; 1='Disabled'; 2='Queued'; 3='Ready'; 4='Running' }; "
    "$rows = @($svc.GetFolder('\\').GetTasks(1) | Where-Object { $_.Name -like 'Sulde-*' } | ForEach-Object { "
    "$s = [int]$_.State; "
    "[ordered]@{ name = [string]$_.Name; path = '\\'; enabled = [bool]$_.Enabled; "
    "state = $(if ($st.ContainsKey($s)) { $st[$s] } else { 'Unknown' }); last_task_result = [int]$_.LastTaskResult } }); "
    "} catch { "
    "$rows = @(Get-ScheduledTask -ErrorAction Stop | Where-Object { $_.TaskName -like 'Sulde-*' } | "
    "ForEach-Object { $info = Get-ScheduledTaskInfo -TaskName $_.TaskName -TaskPath $_.TaskPath -ErrorAction Stop; "
    "[ordered]@{ name = [string]$_.TaskName; path = [string]$_.TaskPath; enabled = [bool]$_.Settings.Enabled; "
    "state = [string]$_.State; last_task_result = $info.LastTaskResult } }); "
    "} "
    "ConvertTo-Json -InputObject $rows -Depth 4 -Compress"
)
ELIGIBLE_DEPLOYMENT_STATES = {
    "installed_live_unverified",
    "active",
    "generation_verified",
}


def _read_json_object(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError):
        return None
    return value if isinstance(value, dict) else None


def _scheduler_inventory_sha256(
    managed: set[str],
    retired: set[str],
) -> str:
    payload = "managed\0" + "\0".join(sorted(managed))
    payload += "\nretired\0" + "\0".join(sorted(retired))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _is_test_mode() -> bool:
    return os.environ.get("SULDE_TEST_MODE", "").strip().lower() in {"1", "true", "yes", "on"}


def _scheduler_label_prefix(scheduler: Any) -> str:
    return "Sulde-" if scheduler == WINDOWS_SCHEDULER else "com.sulde."


def _unobserved_scheduler_probe(
    reasons: list[str],
    managed: set[str],
    inventory_sha256: str,
    *,
    authority: str = LAUNCHD_SCHEDULER_AUTHORITY,
) -> dict[str, Any]:
    return {
        "status": "degraded", "probe_status": "unobserved",
        "reasons": list(dict.fromkeys(reasons)), "managed": len(managed), "loaded": None,
        "disabled_labels": [], "missing_labels": [], "missing_observed": False,
        "failed_labels": {}, "retired_loaded_labels": [],
        "inventory_sha256": inventory_sha256, "authority": authority,
    }


def _extract_owner(home_or_owner: Path | dict[str, Any]) -> tuple[dict[str, Any], Any]:
    if isinstance(home_or_owner, dict):
        source = home_or_owner
        owner = {
            "status": source.get("status", source.get("runtime_owner_status")),
            "executable": source.get("executable") or ("available-runtime" if source.get("runtime_available") is True else ""),
            "scheduler": source.get("scheduler", source.get("runtime_scheduler")),
            "managed_labels": source.get("managed_labels", source.get("runtime_managed_labels")),
            "retired_labels": source.get("retired_labels", source.get("runtime_retired_labels")),
            "disabled_labels": source.get("disabled_labels", source.get("runtime_disabled_labels")),
        }
        return owner, source.get("runtime_available")
    return _read_json_object(home_or_owner.expanduser() / RUNTIME_OWNER_NAME) or {}, None


def _run_windows_task_list(runner: Callable[..., Any] | None) -> tuple[str | None, str | None]:
    if runner is None and _is_test_mode():
        return None, "scheduler_probe_not_injected"
    system_root = Path(os.environ.get("SystemRoot") or os.environ.get("SYSTEMROOT") or 'C' ':/Windows')
    powershell = system_root / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    selected_runner = runner or subprocess.run
    try:
        completed = selected_runner(
            [str(powershell), "-NoProfile", "-NonInteractive", "-Command", _WINDOWS_TASK_QUERY],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=5, check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired, TypeError, ValueError):
        completed = None
    if completed is None or getattr(completed, "returncode", None) != 0:
        return None, "windows_scheduler_query_unavailable"
    stdout = getattr(completed, "stdout", None)
    return (stdout, None) if isinstance(stdout, str) else (None, "windows_scheduler_query_unavailable")


def _windows_scheduler_probe(
    managed: set[str],
    retired: set[str],
    inventory_sha256: str,
    reasons: list[str],
    *,
    windows_tasks: list[dict[str, Any]] | None,
    windows_tasks_output: str | None,
    runner: Callable[..., Any] | None,
) -> dict[str, Any]:
    if windows_tasks is not None:
        task_rows: Any = windows_tasks
    else:
        if windows_tasks_output is None:
            windows_tasks_output, probe_error = _run_windows_task_list(runner)
            if probe_error is not None:
                reasons.append(probe_error)
                return _unobserved_scheduler_probe(reasons, managed, inventory_sha256, authority=WINDOWS_SCHEDULER_AUTHORITY)
        try:
            task_rows = json.loads(windows_tasks_output.lstrip("\ufeff")) if isinstance(windows_tasks_output, str) else None
        except (json.JSONDecodeError, TypeError, ValueError):
            task_rows = None
    if not isinstance(task_rows, list) or not all(isinstance(row, dict) for row in task_rows):
        reasons.append("windows_scheduler_query_unavailable")
        return _unobserved_scheduler_probe(reasons, managed, inventory_sha256, authority=WINDOWS_SCHEDULER_AUTHORITY)
    observed_labels = managed | retired
    observed = {
        row["name"]: row
        for row in task_rows
        if isinstance(row.get("name"), str) and row["name"] in observed_labels and row.get("path") == "\\"
    }
    missing = sorted(managed - observed.keys())
    retired_loaded = sorted(retired & observed.keys())
    disabled = sorted(
        label for label in managed
        if label in observed and (observed[label].get("enabled") is not True or str(observed[label].get("state") or "") == "Disabled")
    )
    failed: dict[str, str] = {}
    for label in sorted(managed):
        if label not in observed or label in disabled:
            continue
        row = observed[label]
        if str(row.get("state") or "") in {"Running", "Queued"}:
            continue
        result = row.get("last_task_result")
        if isinstance(result, int) and not isinstance(result, bool) and result not in WINDOWS_TASK_OK_RESULTS:
            failed[label] = str(result)
    for condition, reason in (
        (missing, "managed_actors_missing"),
        (retired_loaded, "retired_actors_loaded"),
        (disabled, "windows_task_disabled"),
        (failed, "managed_actor_last_exit_nonzero"),
    ):
        if condition:
            reasons.append(reason)
    return {
        "status": "ready" if not reasons else "degraded", "probe_status": "observed",
        "reasons": list(dict.fromkeys(reasons)), "managed": len(managed),
        "loaded": len([label for label in managed if label in observed and label not in disabled]),
        "disabled_labels": disabled, "missing_labels": missing, "missing_observed": True,
        "failed_labels": failed, "retired_loaded_labels": retired_loaded,
        "inventory_sha256": inventory_sha256, "authority": WINDOWS_SCHEDULER_AUTHORITY,
    }


def _run_launchctl_list(
    runner: Callable[..., Any] | None,
    aqua_session_available: bool | None,
) -> tuple[str | None, str | None]:
    if runner is None and _is_test_mode():
        return None, "scheduler_probe_not_injected"
    if aqua_session_available is None:
        try:
            aqua_session_available = bool(os.getuid() != 0 and Path("/dev/console").stat().st_uid == os.getuid())
        except (AttributeError, OSError):
            aqua_session_available = False
    if aqua_session_available is not True:
        return None, "aqua_user_domain_unavailable"
    selected_runner = runner or subprocess.run
    try:
        completed = selected_runner(
            ["launchctl", "list"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5, check=False,
        )
    except (OSError, subprocess.TimeoutExpired, TypeError, ValueError):
        completed = None
    if completed is None or getattr(completed, "returncode", None) != 0:
        return None, "launchctl_list_unavailable"
    stdout = getattr(completed, "stdout", None)
    return (stdout, None) if isinstance(stdout, str) else ("", "launchctl_list_unavailable")


def scheduler_process_projection(
    home_or_owner: Path | dict[str, Any],
    *,
    platform_name: str | None = None,
    launchctl_list_output: str | None = None,
    windows_tasks_output: str | None = None,
    windows_tasks: list[dict[str, Any]] | None = None,
    runner: Callable[..., Any] | None = None,
    aqua_session_available: bool | None = None,
) -> dict[str, Any]:
    """Observe only minimal OS scheduler truth for the persisted actor set."""
    owner, explicit_available = _extract_owner(home_or_owner)
    scheduler = owner.get("scheduler")
    label_prefix = _scheduler_label_prefix(scheduler)
    managed_values, retired_values = owner.get("managed_labels"), owner.get("retired_labels")
    managed = {str(label) for label in (managed_values if isinstance(managed_values, list) else []) if str(label).startswith(label_prefix)}
    retired = {str(label) for label in (retired_values if isinstance(retired_values, list) else []) if str(label).startswith(label_prefix)}
    inventory_sha256 = _scheduler_inventory_sha256(managed, retired)
    executable = str(owner.get("executable") or "")
    executable_available = (
        explicit_available is True if explicit_available is not None
        else bool(executable and (Path(executable).expanduser().is_file() or shutil.which(executable) is not None))
    )
    reasons: list[str] = []
    if owner.get("status") != "active":
        reasons.append("runtime_owner_not_active")
    if not executable_available:
        reasons.append("runtime_provider_unavailable")
    if not managed:
        reasons.append("managed_actor_inventory_missing")
    selected_platform = (platform_name or sys.platform).lower()
    is_windows = selected_platform in {"win32", "windows", "nt"}
    if scheduler == WINDOWS_SCHEDULER:
        if not is_windows:
            reasons.append("windows_scheduler_runtime_unavailable")
            return _unobserved_scheduler_probe(reasons, managed, inventory_sha256, authority=WINDOWS_SCHEDULER_AUTHORITY)
        return _windows_scheduler_probe(
            managed, retired, inventory_sha256, reasons,
            windows_tasks=windows_tasks, windows_tasks_output=windows_tasks_output, runner=runner,
        )
    if is_windows and scheduler != "launchd":
        reasons.append("windows_scheduler_not_configured")
        return _unobserved_scheduler_probe(reasons, managed, inventory_sha256, authority=WINDOWS_SCHEDULER_AUTHORITY)
    if scheduler != "launchd" or selected_platform != "darwin":
        reasons.append("launchd_runtime_unavailable")
        return _unobserved_scheduler_probe(reasons, managed, inventory_sha256)
    if launchctl_list_output is None:
        launchctl_list_output, probe_error = _run_launchctl_list(runner, aqua_session_available)
        if probe_error is not None and launchctl_list_output is None:
            reasons.append(probe_error)
            return _unobserved_scheduler_probe(reasons, managed, inventory_sha256)
        if probe_error is not None:
            reasons.append(probe_error)
    if not isinstance(launchctl_list_output, str):
        reasons.append("launchctl_list_unavailable")
        launchctl_list_output = ""
    loaded: dict[str, tuple[str, str]] = {}
    observed_labels = managed | retired
    for line in launchctl_list_output.splitlines():
        fields = line.split()
        if len(fields) >= 3 and fields[-1] in observed_labels:
            loaded[fields[-1]] = (fields[0], fields[1])
    missing = sorted(managed - loaded.keys())
    failed = {
        label: status for label, (pid, status) in loaded.items()
        if label in managed and pid == "-" and status not in {"-", "0"}
    }
    retired_loaded = sorted(retired & loaded.keys())
    for condition, reason in (
        (missing, "managed_actors_missing"),
        (failed, "managed_actor_last_exit_nonzero"),
        (retired_loaded, "retired_actors_loaded"),
    ):
        if condition:
            reasons.append(reason)
    return {
        "status": "ready" if not reasons else "degraded", "probe_status": "observed",
        "reasons": list(dict.fromkeys(reasons)), "managed": len(managed),
        "loaded": len(managed & loaded.keys()), "missing_labels": missing,
        "missing_observed": True, "failed_labels": failed,
        "retired_loaded_labels": retired_loaded, "inventory_sha256": inventory_sha256,
        "authority": LAUNCHD_SCHEDULER_AUTHORITY,
    }


def _read_digest_file(path_str: str) -> bytes:
    with open(path_str, "rb") as handle:
        return handle.read()


def runtime_tree_digest(root: Path) -> str:
    """Hash the immutable runtime using the installer/scheduler algorithm."""
    selected = root.expanduser().resolve()
    if not selected.is_dir():
        raise OSError(f"runtime tree is missing: {selected}")
    root_str = str(selected)
    entries: list[tuple[Path, str, bytes]] = []
    for dirpath, dirnames, filenames in os.walk(root_str):
        dirnames[:] = [name for name in dirnames if name != "__pycache__"]
        for name in filenames:
            if name == ".DS_Store" or Path(name).suffix == ".pyc":
                continue
            full = os.path.join(dirpath, name)
            if not os.path.isfile(full):
                continue
            rel = os.path.relpath(full, root_str).replace("\\", "/").encode("utf-8")
            entries.append((Path(full), full, rel))
    entries.sort(key=lambda item: item[0])
    digest = hashlib.sha256()
    batch_size = 64
    if len(entries) >= 32:
        with ThreadPoolExecutor(max_workers=8) as pool:
            for offset in range(0, len(entries), batch_size):
                batch = entries[offset : offset + batch_size]
                for (_, _, rel), data in zip(batch, pool.map(_read_digest_file, (item[1] for item in batch))):
                    digest.update(len(rel).to_bytes(8, "big"))
                    digest.update(rel)
                    digest.update(data)
    else:
        for _, full, rel in entries:
            digest.update(len(rel).to_bytes(8, "big"))
            digest.update(rel)
            with open(full, "rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
    return digest.hexdigest()


def _resolved_path(value: Any) -> Path | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return Path(text).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def _execution_runtime_root() -> Path:
    configured = os.environ.get("SULDE_RUNTIME_ROOT")
    if configured:
        return Path(configured).expanduser().resolve()
    return Path(__file__).resolve().parents[2]


def _module_runtime_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _advisory_module_generation(runtime_root: Path) -> str:
    path = runtime_root / "scripts/kb/guardian_advisory.py"
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def _artifact_readiness(
    deployment: dict[str, Any] | None,
    execution_root: Path,
    module_root: Path,
    actual_digest: str,
    digest_error: str,
    *,
    cross_host_observer: bool = False,
) -> dict[str, Any]:
    deployment_root = _resolved_path((deployment or {}).get("runtime_root"))
    deployment_generation = str((deployment or {}).get("generation") or "")
    deployment_digest = str((deployment or {}).get("runtime_tree_sha256") or "")
    isolated_test_override = (
        os.environ.get("SULDE_TEST_MODE", "").strip().lower()
        in {"1", "true", "yes", "on"}
    )
    loaded_module_generation = _advisory_module_generation(execution_root)
    artifact_gates = {
        "deployment_generation_present": deployment is not None,
        "deployment_state_eligible": bool(
            deployment
            and str(deployment.get("status") or "") in ELIGIBLE_DEPLOYMENT_STATES
        ),
        "deployment_runtime_root_matches": bool(
            deployment_root is not None and deployment_root == execution_root
        ),
        "executing_module_matches_runtime": bool(
            module_root == execution_root
            or isolated_test_override
            or cross_host_observer
        ),
        "deployment_tree_digest_matches": bool(
            actual_digest and deployment_digest == actual_digest
        ),
        "deployment_generation_matches_tree": bool(
            deployment_generation
            and deployment_generation.endswith(f":{actual_digest}")
        ),
        "loaded_advisory_module_present": bool(loaded_module_generation),
    }
    artifact_reasons = [name for name, passed in artifact_gates.items() if not passed]
    if digest_error:
        artifact_reasons.append(f"runtime_tree_digest_error:{digest_error}")
    return {
        "status": "ready" if all(artifact_gates.values()) else "degraded",
        "gates": artifact_gates,
        "reasons": artifact_reasons,
        "deployment_status": str((deployment or {}).get("status") or "missing"),
        "generation": deployment_generation or None,
        "runtime_root": str(execution_root),
        "executing_module_root": str(module_root),
        "observer_scope": (
            "cross_host_codex_owner" if cross_host_observer else "local_runtime"
        ),
        "runtime_tree_sha256": actual_digest or None,
        "loaded_module_generation": loaded_module_generation or None,
        "authority": "immutable_artifact_generation",
    }


def _is_installed_agy_runtime(root: Path) -> bool:
    parts = [p.lower() for p in root.parts]
    if ".gemini" in parts and "plugins" in parts and root.name.lower() == "runtime":
        return True
    return (root.parent / ".antigravity-plugin" / "generation.json").is_file()


def _agy_only_deployment_view(execution_root: Path) -> dict[str, Any] | None:
    seal = _read_json_object(execution_root.parent / ".antigravity-plugin" / "generation.json")
    if (
        not isinstance(seal, dict)
        or seal.get("schema") != "sulde-delivery-generation-v1"
        or seal.get("provider") != "agy"
        or not isinstance(seal.get("generation"), str)
        or not isinstance(seal.get("runtime_tree_sha256"), str)
    ):
        return None
    return {
        "provider": "agy",
        "status": "generation_verified",
        "runtime_root": str(execution_root),
        "generation": seal["generation"],
        "runtime_tree_sha256": seal["runtime_tree_sha256"],
    }


def _resolve_deployment_snapshot(
    home: Path,
    provider: str | None,
) -> tuple[
    dict[str, Any] | None, dict[str, Any] | None, Path | None, Path | None,
    Path, Path, bool, str, str,
]:
    deployment = _read_json_object(home / DEPLOYMENT_GENERATION_NAME)
    owner = _read_json_object(home / RUNTIME_OWNER_NAME)
    deployment_root = _resolved_path((deployment or {}).get("runtime_root"))
    owner_root = _resolved_path((owner or {}).get("runtime_root"))
    execution_root = _execution_runtime_root()
    module_root = _module_runtime_root()
    cross_host_observer = False
    if (
        not os.environ.get("SULDE_RUNTIME_ROOT")
        and (_is_installed_claude_runtime(module_root) or _is_installed_agy_runtime(module_root))
        and isinstance(deployment, dict)
        and deployment.get("provider") == "codex"
        and str(deployment.get("status") or "") in ELIGIBLE_DEPLOYMENT_STATES
        and deployment_root is not None
        and deployment_root.is_dir()
        and (deployment_root.parent / ".codex-plugin" / "generation.json").is_file()
    ):
        execution_root = deployment_root
        cross_host_observer = True
    elif deployment is None and (provider == "agy" or _is_installed_agy_runtime(execution_root)):
        agy_view = _agy_only_deployment_view(execution_root)
        if agy_view is not None:
            deployment = agy_view
            deployment_root = execution_root
    actual_digest = ""
    digest_error = ""
    try:
        actual_digest = runtime_tree_digest(execution_root)
    except (OSError, RuntimeError, ValueError) as error:
        digest_error = type(error).__name__
    return (
        deployment, owner, deployment_root, owner_root,
        execution_root, module_root, cross_host_observer, actual_digest, digest_error,
    )


def _deployment_readiness(
    home: Path,
    provider: str | None,
    scheduler_probe: dict[str, Any] | None = None,
    *,
    _snapshot: tuple[Any, ...] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate artifact bytes and scheduler ownership as distinct domains."""
    (
        deployment, owner, deployment_root, owner_root,
        execution_root, module_root, cross_host_observer, actual_digest, digest_error,
    ) = _snapshot if _snapshot is not None else _resolve_deployment_snapshot(home, provider)

    artifact = _artifact_readiness(
        deployment,
        execution_root,
        module_root,
        actual_digest,
        digest_error,
        cross_host_observer=cross_host_observer,
    )
    deployment_generation = str((deployment or {}).get("generation") or "")
    owner_generation = str((owner or {}).get("generation") or "")
    deployment_digest = str((deployment or {}).get("runtime_tree_sha256") or "")
    owner_digest = str((owner or {}).get("runtime_tree_sha256") or "")
    deployment_labels = (deployment or {}).get("managed_labels")
    owner_labels = (owner or {}).get("managed_labels")
    owner_retired_labels = (owner or {}).get("retired_labels")
    expected_managed = {
        str(value)
        for value in (owner_labels if isinstance(owner_labels, list) else [])
    }
    expected_retired = {
        str(value)
        for value in (
            owner_retired_labels if isinstance(owner_retired_labels, list) else []
        )
    }
    expected_inventory_sha256 = _scheduler_inventory_sha256(
        expected_managed,
        expected_retired,
    )
    executable = str((owner or {}).get("executable") or "")
    executable_available = bool(
        executable
        and (
            Path(executable).expanduser().is_file()
            or shutil.which(executable) is not None
        )
    )
    environment_generation = str(os.environ.get("SULDE_RUNTIME_GENERATION") or "")
    gates = {
        "artifact_generation_ready": artifact["status"] == "ready",
        "runtime_owner_present": owner is not None,
        "runtime_owner_active": bool(owner and owner.get("status") == "active"),
        "provider_matches": bool(
            deployment
            and owner
            and deployment.get("provider") == owner.get("provider")
        ),
        "runtime_root_matches": bool(
            deployment_root is not None
            and owner_root is not None
            and deployment_root == owner_root == execution_root
        ),
        "runtime_tree_digest_matches": bool(
            actual_digest
            and deployment_digest == owner_digest == actual_digest
        ),
        "generation_matches": bool(
            deployment_generation
            and deployment_generation == owner_generation
            and deployment_generation.endswith(f":{actual_digest}")
        ),
        "environment_generation_matches": bool(
            not environment_generation
            or environment_generation == deployment_generation
        ),
        "managed_actor_inventory_matches": bool(
            isinstance(deployment_labels, list)
            and bool(deployment_labels)
            and isinstance(owner_labels, list)
            and sorted(str(value) for value in deployment_labels)
            == sorted(str(value) for value in owner_labels)
        ),
        "runtime_executable_available": executable_available,
        "scheduler_process_ready": bool(
            isinstance(scheduler_probe, dict)
            and scheduler_probe.get("status") == "ready"
            and scheduler_probe.get("probe_status") == "observed"
            and scheduler_probe.get("managed") == len(expected_managed)
            and scheduler_probe.get("loaded") == len(expected_managed)
            and not scheduler_probe.get("disabled_labels")
            and scheduler_probe.get("missing_labels") == []
            and scheduler_probe.get("failed_labels") == {}
            and scheduler_probe.get("retired_loaded_labels") == []
            and scheduler_probe.get("inventory_sha256") == expected_inventory_sha256
        ),
    }
    reasons = [name for name, passed in gates.items() if not passed]
    reasons.extend(reason for reason in artifact["reasons"] if reason not in reasons)
    if scheduler_probe is None:
        reasons.append("scheduler_probe:unobserved")
    elif scheduler_probe.get("status") != "ready":
        probe_reasons = scheduler_probe.get("reasons")
        reasons.extend(
            f"scheduler_probe:{reason}"
            for reason in (probe_reasons if isinstance(probe_reasons, list) else [])
        )
    scheduler = {
        "status": "ready" if all(gates.values()) else "degraded",
        "gates": gates,
        "reasons": reasons,
        "deployment_status": str((deployment or {}).get("status") or "missing"),
        "runtime_owner_status": str((owner or {}).get("status") or "missing"),
        "provider": str((owner or {}).get("provider") or provider or "unknown"),
        "generation": deployment_generation or None,
        "runtime_root": str(execution_root),
        "executing_module_root": str(module_root),
        "runtime_tree_sha256": actual_digest or None,
        "telemetry_authority": "delivery_integrity_only",
        "process_probe": scheduler_probe,
    }
    return artifact, scheduler


def _provider(value: str | None, home: Path) -> str | None:
    candidate = str(
        value
        or os.environ.get("SULDE_HOST_PROVIDER")
        or os.environ.get("SULDE_LLM_PROVIDER")
        or ""
    ).strip().lower()
    if candidate in {"claude", "codex", "agy"}:
        return candidate
    try:
        owner = json.loads((home / RUNTIME_OWNER_NAME).read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError):
        return None
    candidate = str(owner.get("provider") or "").strip().lower()
    return candidate if candidate in {"claude", "codex", "agy"} else None


def _session_id(value: str | None, provider: str | None) -> str:
    if value:
        return value.strip()
    candidates = [os.environ.get("SULDE_HOST_SESSION_ID")]
    if provider == "codex":
        candidates.append(os.environ.get("CODEX_THREAD_ID"))
    elif provider == "claude":
        candidates.append(os.environ.get("CLAUDE_SESSION_ID"))
    elif provider == "agy":
        candidates.extend((os.environ.get("ANTIGRAVITY_CONVERSATION_ID"), os.environ.get("AGY_CONVERSATION_ID")))
    return next((str(item).strip() for item in candidates if str(item or "").strip()), "")


def _workspace(value: Path | str | None, session_id: str) -> Path | str | None:
    if value is not None and str(value).strip():
        return value
    configured = os.environ.get("SULDE_WORKSPACE_ROOT")
    if configured:
        return configured
    # A background scheduler's cwd is not an interactive workspace fact.
    return os.getcwd() if session_id else None


def project(
    home: Path,
    *,
    provider: str | None = None,
    session_id: str | None = None,
    workspace: Path | str | None = None,
    expected_runtime_sha256: str | None = None,
    scheduler_probe: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Project advisory-v1 delivery and runtime health without legacy control coupling."""
    selected_home = home.expanduser()
    selected_provider = _provider(provider, selected_home)
    selected_session = _session_id(session_id, selected_provider)
    selected_workspace = _workspace(workspace, selected_session)
    if scheduler_probe is None:
        with ThreadPoolExecutor(max_workers=2) as pool:
            probe_future = pool.submit(scheduler_process_projection, selected_home)
            snapshot_future = pool.submit(_resolve_deployment_snapshot, selected_home, selected_provider)
            scheduler_probe = probe_future.result()
            snapshot = snapshot_future.result()
        artifact, scheduler = _deployment_readiness(
            selected_home, selected_provider, scheduler_probe, _snapshot=snapshot,
        )
    else:
        artifact, scheduler = _deployment_readiness(
            selected_home, selected_provider, scheduler_probe,
        )
    if not selected_session:
        host = {
            "schema": "sulde-host-capability-contract-v1",
            "provider": selected_provider or "unknown",
            "status": "unobserved",
            "interactive_status": "unobserved",
            "supervision_status": "unobserved",
            "approval_required": False,
            "approval_status": "unobserved",
            "capabilities": {},
            "reason": "current_session_missing",
            "telemetry_authority": "integrity_only_not_permission_authority",
        }
    elif selected_provider is None:
        host = {
            "schema": "sulde-host-capability-contract-v1",
            "provider": "unknown",
            "status": "unavailable",
            "interactive_status": "unobserved",
            "approval_required": False,
            "approval_status": "unobserved",
            "capabilities": {},
            "telemetry_authority": "integrity_only_not_permission_authority",
        }
    else:
        host = readiness_projection(
            selected_home,
            provider=selected_provider,
            session_id=selected_session or None,
            workspace=selected_workspace,
            expected_runtime_sha256=expected_runtime_sha256,
            approval_required=False,
            now=now,
        )
        host["telemetry_authority"] = "integrity_only_not_permission_authority"

    interactive_gates = {
        "artifact_generation_ready": artifact.get("status") == "ready",
        "provider_selected": selected_provider is not None,
        "current_session_bound": bool(selected_session),
        "workspace_bound": selected_workspace is not None,
        "host_interactive_fresh": host.get("status") == "interactive_ready",
        "host_supervision_fresh": host.get("supervision_status") == "live_verified",
    }
    interactive_reasons = [
        name for name, passed in interactive_gates.items() if not passed
    ]
    interactive_status = (
        "unobserved"
        if not selected_session
        else "ready"
        if all(interactive_gates.values())
        else "degraded"
    )
    interactive = {
        "status": interactive_status,
        "scope": "advisory_delivery",
        "execution_authority": False,
        "gates": interactive_gates,
        "reasons": interactive_reasons,
        "session_bound": bool(selected_session),
        "workspace_bound": selected_workspace is not None,
        "permission_authority": "native_host",
        "host_provenance_authority": "telemetry_integrity_only",
    }
    readiness_scope = "interactive" if selected_session else "scheduler"
    selected = interactive if selected_session else scheduler
    return {
        "schema": SCHEMA,
        "supervision_mode": "advisory-v1",
        "status": selected["status"],
        "readiness_scope": readiness_scope,
        "artifact_generation_readiness": artifact,
        "scheduler_readiness": scheduler,
        "interactive_readiness": interactive,
        "domains": {
            "artifact_generation": artifact,
            "scheduler": scheduler,
            "interactive": interactive,
        },
        "provider": selected_provider,
        "session_bound": bool(selected_session),
        "workspace_bound": selected_workspace is not None,
        "approval_required": False,
        "gates": selected["gates"],
        "reasons": selected["reasons"],
        "host_readiness": host,
        "authority": {
            "host_provenance": "telemetry_integrity_only",
            "permission": "native_host",
        },
    }
