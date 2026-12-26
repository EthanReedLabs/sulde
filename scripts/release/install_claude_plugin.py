#!/usr/bin/env python3
"""Install or upgrade Sulde for Claude Code with pre-publish smoke and rollback."""

from __future__ import annotations

import argparse, json, os, re, shutil, stat, subprocess, sys, tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import stage_plugin, sulde_paths, claude_statusline, launcher_contract  # noqa: E402
from operational_readiness import ELIGIBLE_DEPLOYMENT_STATES  # noqa: E402
from sulde.platform.path_guard import is_reparse_or_symlink, read_bounded_regular_bytes  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
MARKETPLACE_NAME, PLUGIN_NAME = "sulde", "sulde-cc"
PLUGIN_SELECTOR = f"{PLUGIN_NAME}@{MARKETPLACE_NAME}"
DEFAULT_CLAUDE_EXECUTABLE = "claude"
MAX_REGISTRY_BYTES = 2 * 1024 * 1024
LAUNCHER_SNAPSHOT_NAMES = (*(s.name for s in launcher_contract.LAUNCHERS), launcher_contract.MANIFEST_NAME, launcher_contract.COMMAND_EFFECT_MANIFEST_NAME)
VETO_KEYS = frozenset({"decision", "permissionDecision", "permissionDecisionReason", "updatedInput", "continue", "stopReason", "suppressOutput"})
FORBIDDEN_HOOK_MARKERS = ("Traceback", "ModuleNotFoundError", "hook_python_unavailable", "advisory_unavailable")


class InstallError(RuntimeError):
    """Claude plugin install failed; optional structured report carries rollback state."""
    def __init__(self, message: str, *, report: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.report = report


@dataclass(frozen=True)
class CommandResult:
    command: tuple[str, ...]; returncode: int; stdout: str; stderr: str


Runner = Callable[..., CommandResult]


def configure_utf8_stdio() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (LookupError, OSError, ValueError):
                pass


def run_command(
    command: Sequence[str], *, input_text: str | None = None, environment: dict[str, str] | None = None,
    cwd: Path | None = None, timeout: float = 120.0, check: bool = True,
) -> CommandResult:
    rendered = tuple(str(part) for part in command)
    try:
        completed = subprocess.run(
            list(rendered), input=input_text, env=environment, cwd=cwd, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout, check=False,
            creationflags=0x08000000 if os.name == "nt" else 0,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise InstallError(f"command unavailable: {' '.join(rendered)}: {exc}") from exc
    result = CommandResult(rendered, completed.returncode, completed.stdout, completed.stderr)
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()[-1000:]
        raise InstallError(f"command failed exit={result.returncode}: {' '.join(rendered)}: {detail}")
    return result


def claude_plugin_version(source_root: Path = ROOT) -> str:
    payload = _read_json_object(source_root / ".claude-plugin" / "plugin.json", required=True)
    version = payload.get("version") if payload else None
    if not isinstance(version, str) or not version.strip():
        raise InstallError("Claude plugin.json is missing a valid version string")
    return version.strip()


def default_artifact_root(source_root: Path = ROOT) -> Path:
    version = re.sub(r"[^0-9A-Za-z._-]+", "-", claude_plugin_version(source_root))
    plat = "windows" if os.name == "nt" else "posix"
    res = run_command(["git", "rev-parse", "--short=12", "HEAD"], cwd=source_root, timeout=10, check=False)
    sha = res.stdout.strip() if res.returncode == 0 and re.fullmatch(r"[0-9a-f]{7,40}", res.stdout.strip()) else "working"
    return sulde_paths.sulde_home() / "artifacts" / f"sulde-{version}-{plat}-{sha}" / "claude"


def _read_json_object(path: Path, *, required: bool = False) -> dict[str, Any] | None:
    if not os.path.lexists(path):
        if required:
            raise InstallError(f"required JSON file is missing: {path}")
        return None
    if is_reparse_or_symlink(path) or os.path.isdir(path):
        raise InstallError(f"refusing unsafe JSON path: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags)
        with os.fdopen(fd, "rb") as handle:
            st = os.fstat(handle.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_REGISTRY_BYTES:
                raise InstallError(f"JSON file is not a bounded regular file: {path}")
            raw = handle.read(MAX_REGISTRY_BYTES + 1)
    except InstallError:
        raise
    except OSError as exc:
        raise InstallError(f"cannot read JSON file: {path}: {exc}") from exc
    try:
        parsed = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise InstallError(f"invalid JSON file: {path}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise InstallError(f"JSON root must be an object: {path}")
    return parsed


def _atomic_write_bytes(path: Path, data: bytes, mode: int | None = None) -> None:
    if is_reparse_or_symlink(path) or is_reparse_or_symlink(path.parent):
        raise InstallError(f"refusing symlink or reparse write target: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None and os.name != "nt":
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _detect_codex_seal(kb_home: Path) -> dict[str, Any]:
    dep = _read_json_object(kb_home / launcher_contract.DEPLOYMENT_GENERATION_NAME)
    man = _read_json_object(sulde_paths.launcher_home(kb_home) / "bin" / launcher_contract.MANIFEST_NAME)
    dep_codex = bool(dep and dep.get("provider") == "codex" and dep.get("status") in ELIGIBLE_DEPLOYMENT_STATES)
    dep_agy = bool(dep and dep.get("provider") == "agy" and dep.get("status") in ELIGIBLE_DEPLOYMENT_STATES)
    runner_val = man.get("scheduler_runner") if man else None
    man_provider = man.get("provider") if man else None
    man_codex = bool(man and (
        man_provider == "codex"
        or (
            man_provider not in {"claude", "agy"}
            and (bool(man.get("codex_hook_surface_sha256")) or (isinstance(runner_val, str) and bool(runner_val.strip())))
        )
    ))
    man_agy = bool(man and man_provider == "agy")
    codex_sealed = dep_codex or man_codex
    agy_sealed = (not codex_sealed) and (dep_agy or man_agy)
    source_root = (man or {}).get("source_root") or (dep or {}).get("runtime_root")
    generation = (man or {}).get("generation") or (dep or {}).get("generation")
    return {
        "codex_sealed": codex_sealed, "agy_sealed": agy_sealed,
        "sealed_provider": "codex" if codex_sealed else ("agy" if agy_sealed else None),
        "deployment_active": dep_codex or dep_agy, "manifest_codex": man_codex, "manifest_agy": man_agy,
        "source_root": source_root if isinstance(source_root, str) and source_root else None,
        "generation": generation if isinstance(generation, str) and generation else None,
    }


def _probe_statusline_launcher(kb_home: Path, runner: Runner) -> dict[str, Any]:
    launcher = sulde_paths.launcher_home(kb_home) / "bin" / "sulde-statusline.py"
    if not os.path.lexists(launcher) or is_reparse_or_symlink(launcher) or not launcher.is_file():
        return {"healthy": False, "error": f"statusline launcher missing or unsafe: {launcher}"}
    py = launcher_contract.runtime_interpreter(kb_home)
    exe = str(py) if py.is_file() else sys.executable
    res = runner([exe, "-B", str(launcher), "--sulde-launcher-probe"], timeout=10.0, check=False)
    if res.returncode != 0:
        return {"healthy": False, "error": (res.stderr or res.stdout).strip() or f"exit={res.returncode}"}
    try:
        payload = json.loads(res.stdout.strip())
    except ValueError:
        return {"healthy": False, "error": "statusline launcher probe returned invalid JSON"}
    if not isinstance(payload, dict) or payload.get("healthy") is not True or payload.get("launcher") != "sulde-statusline.py":
        return {"healthy": False, "error": "statusline launcher probe did not confirm healthy wiring", "probe": payload}
    return {"healthy": True, "probe": payload}


def _smoke_python() -> str:
    candidate = shutil.which("python3")
    if candidate and not (os.name == "nt" and "windowsapps" in candidate.lower()):
        return candidate
    return sys.executable


def _find_veto_key(value: Any) -> str | None:
    if isinstance(value, dict):
        for key, item in value.items():
            if key in VETO_KEYS:
                return str(key)
            if (nested := _find_veto_key(item)) is not None:
                return nested
    elif isinstance(value, list):
        for item in value:
            if (nested := _find_veto_key(item)) is not None:
                return nested
    return None


def _assert_hook_result(case_name: str, result: CommandResult) -> None:
    if result.returncode != 0:
        raise InstallError(f"pre-publish hook smoke failed ({case_name}) exit={result.returncode}: {result.stderr.strip()}")
    combined = f"{result.stdout}\n{result.stderr}"
    for marker in FORBIDDEN_HOOK_MARKERS:
        if marker in combined:
            raise InstallError(f"pre-publish hook smoke emitted forbidden marker '{marker}' ({case_name})")
    raw = result.stdout.strip()
    if not raw:
        return
    chunks = [raw] if raw.startswith("{") else [ln.strip() for ln in raw.splitlines() if ln.strip().startswith("{")]
    for chunk in chunks:
        try:
            parsed = json.loads(chunk)
        except ValueError:
            continue
        if (veto := _find_veto_key(parsed)) is not None:
            raise InstallError(f"pre-publish hook smoke emitted forbidden veto key '{veto}' ({case_name})")


def _smoke_staged_hooks(staged: Path, runner: Runner) -> dict[str, Any]:
    py = _smoke_python()
    run_hook = staged / "hooks" / "run_hook.py"
    if not run_hook.is_file():
        raise InstallError(f"staged Claude artifact missing hooks/run_hook.py: {staged}")
    with tempfile.TemporaryDirectory(prefix="sulde-claude-smoke-") as tmp:
        root = Path(tmp)
        project, smoke_home, smoke_sulde = root / "project", root / "home", root / "sulde_home"
        smoke_kb = smoke_sulde / "data" / "kb"
        for directory in (project, smoke_home, smoke_kb):
            directory.mkdir(parents=True, exist_ok=True)
        (project / ".sulde-config.yaml").write_text("enabled: true\nenforcement_level: balanced\n", encoding="utf-8")
        sample = project / "sample.py"
        sample.write_text("VALUE = 1\n", encoding="utf-8")
        env = {
            **os.environ, "HOME": str(smoke_home), "USERPROFILE": str(smoke_home), "SULDE_HOME": str(smoke_sulde),
            "SULDE_KB_HOME": str(smoke_kb), "SULDE_CLAUDE_PROJECTS_HOME": str(root / "claude_projects"),
            "SULDE_CLAUDE_SETTINGS": str(root / "claude" / "settings.json"), "CODEX_HOME": str(root / "codex"),
            "CLAUDE_PLUGIN_ROOT": str(staged), "SULDE_NOTIFY": "off", "SULDE_HOST_PROVIDER": "claude",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        for key in ("SULDE_RUNTIME_ROOT", "SULDE_LAUNCHER_HOME", "CLAUDE_CONFIG_DIR", "PYTHONPATH"):
            env.pop(key, None)
        sid, cwd_str = "claude-install-smoke-1", str(project)
        cases = (
            ("PreToolUse", "pre_tool_use.py", {"hook_event_name": "PreToolUse", "session_id": sid, "cwd": cwd_str, "tool_name": "Read", "tool_input": {"file_path": str(sample)}}),
            ("PostToolUse", "post_tool_use.py", {"hook_event_name": "PostToolUse", "session_id": sid, "cwd": cwd_str, "tool_name": "Bash", "tool_input": {"command": "echo ok"}, "tool_response": {"stdout": "ok", "exit_code": 0}}),
            ("PostToolUseFailure", "post_tool_use.py", {"hook_event_name": "PostToolUseFailure", "session_id": sid, "cwd": cwd_str, "tool_name": "Bash", "tool_input": {"command": "false"}, "error": "exit 1"}),
            ("UserPromptSubmit", "user_prompt_submit.py", {"hook_event_name": "UserPromptSubmit", "session_id": sid, "cwd": cwd_str, "prompt": "smoke check status"}),
            ("SessionStart:canon_inject", "canon_inject.py", {"hook_event_name": "SessionStart", "session_id": sid, "cwd": cwd_str}),
            ("SessionStart:session_start", "session_start.py", {"hook_event_name": "SessionStart", "session_id": sid, "cwd": cwd_str}),
            ("PreCompact", "pre_compact.py", {"hook_event_name": "PreCompact", "session_id": sid, "cwd": cwd_str, "transcript_path": ""}),
            ("Notification", "notification.py", {"hook_event_name": "Notification", "session_id": sid, "cwd": cwd_str, "message": "smoke notification"}),
            ("Stop", "stop.py", {"hook_event_name": "Stop", "session_id": sid, "cwd": cwd_str}),
        )
        passed: list[str] = []
        for label, script_name, payload in cases:
            res = runner([py, "-B", str(run_hook), script_name], input_text=json.dumps(payload), environment=env, cwd=project, timeout=15.0, check=False)
            _assert_hook_result(label, res)
            passed.append(label)
    return {"status": "passed", "python": py, "cases": passed}


def _stage_and_publish(
    artifact_root: Path,
    *,
    claude: str,
    runner: Runner,
    source_root: Path = ROOT,
    task_dispatch: str = "auto",
) -> tuple[str, str, dict[str, Any]]:
    if is_reparse_or_symlink(artifact_root) or is_reparse_or_symlink(artifact_root.parent):
        raise InstallError(f"refusing symlink or reparse artifact path: {artifact_root}")
    artifact_root.parent.mkdir(parents=True, exist_ok=True)
    staged = Path(tempfile.mkdtemp(prefix=f".{artifact_root.name}.staging-", dir=artifact_root.parent))
    published = False
    try:
        stager = source_root / "scripts" / "release" / "stage_plugin.py"
        stage_cmd = [sys.executable, "-B", str(stager), "--target", "claude", "--output", str(staged)]
        if task_dispatch != "auto":
            stage_cmd.extend(["--task-dispatch", task_dispatch])
        runner(stage_cmd, cwd=source_root, timeout=120.0, check=True)
        runner([claude, "plugin", "validate", str(staged)], timeout=60.0, check=True)
        staged_digest = stage_plugin.tree_digest(staged)
        reuse_existing = False
        if os.path.lexists(artifact_root):
            if is_reparse_or_symlink(artifact_root) or not artifact_root.is_dir():
                raise InstallError(f"artifact root exists and is not a directory: {artifact_root}")
            if stage_plugin.tree_digest(artifact_root) != staged_digest:
                raise InstallError(f"immutable artifact root already exists with different content: {artifact_root}")
            reuse_existing = True
        smoke_report = _smoke_staged_hooks(staged, runner)
        if stage_plugin.tree_digest(staged) != staged_digest:
            raise InstallError("staged artifact changed during pre-publish hook smoke")
        if reuse_existing:
            return "reused_identical", staged_digest, smoke_report
        os.replace(staged, artifact_root)
        published = True
        return "published_new", staged_digest, smoke_report
    finally:
        if not published and staged.exists():
            shutil.rmtree(staged, ignore_errors=True)


def _extract_plugin_entry(data: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(data, dict):
        return None
    plugins = data.get("plugins")
    raw = plugins.get(PLUGIN_SELECTOR) if isinstance(plugins, dict) else data.get(PLUGIN_SELECTOR)
    if isinstance(raw, list):
        return raw[0] if raw and isinstance(raw[0], dict) else None
    return raw if isinstance(raw, dict) else None


def _marketplace_add_target(entry: dict[str, Any] | None) -> str | None:
    if not isinstance(entry, dict):
        return None
    source = entry.get("source")
    if isinstance(source, str) and source.strip():
        text = source.strip()
        is_remote = text.startswith(("http://", "https://", "git@")) or re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", text)
        return text if is_remote or Path(text).is_dir() else None
    if isinstance(source, dict):
        for key in ("repo", "url"):
            val = source.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        raw_path = source.get("path")
        if isinstance(raw_path, str) and raw_path.strip() and Path(raw_path).is_dir():
            return raw_path
    loc = entry.get("installLocation")
    return loc if isinstance(loc, str) and loc.strip() and Path(loc).is_dir() else None


def _same_directory_source(entry: dict[str, Any] | None, artifact_root: Path) -> bool:
    if not isinstance(entry, dict):
        return False
    source = entry.get("source")
    if isinstance(source, dict):
        if source.get("repo") or source.get("url"):
            return False
        raw = source.get("path")
    elif isinstance(source, str):
        text = source.strip()
        if text.startswith(("http://", "https://", "git@")) or re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", text):
            return False
        raw = text
    else:
        raw = entry.get("installLocation")
    if not isinstance(raw, str) or not raw.strip():
        return False
    try:
        return Path(raw).expanduser().resolve() == artifact_root.expanduser().resolve()
    except OSError:
        return False


def _verify_claude_registry(plugins_dir: Path, artifact_root: Path, expected_version: str) -> tuple[Path, Path]:
    known = _read_json_object(plugins_dir / "known_marketplaces.json", required=True)
    market = known.get(MARKETPLACE_NAME) if known else None
    if not isinstance(market, dict):
        raise InstallError(f"known_marketplaces.json missing '{MARKETPLACE_NAME}' entry")
    raw_loc = market.get("installLocation")
    if not isinstance(raw_loc, str) or not raw_loc.strip():
        raise InstallError("known_marketplaces.json missing installLocation for sulde")
    loc_path = Path(raw_loc).expanduser()
    if is_reparse_or_symlink(loc_path) or not loc_path.is_dir() or loc_path.resolve() != artifact_root.resolve():
        raise InstallError(f"known_marketplaces.json installLocation mismatch: got={raw_loc!r} expected={artifact_root}")
    entry = _extract_plugin_entry(_read_json_object(plugins_dir / "installed_plugins.json", required=True))
    if entry is None:
        raise InstallError(f"installed_plugins.json missing '{PLUGIN_SELECTOR}' entry")
    if entry.get("version") != expected_version:
        raise InstallError(f"installed_plugins.json version mismatch: got={entry.get('version')!r} expected={expected_version!r}")
    raw_install = entry.get("installPath")
    if not isinstance(raw_install, str) or not raw_install.strip():
        raise InstallError("installed_plugins.json missing installPath")
    install_path = Path(raw_install).expanduser()
    run_hook = install_path / "hooks" / "run_hook.py"
    if is_reparse_or_symlink(install_path) or not install_path.is_dir() or not run_hook.is_file() or is_reparse_or_symlink(run_hook) or not run_hook.read_bytes():
        raise InstallError(f"installed plugin installPath or hooks/run_hook.py is unreadable: {install_path}")
    desc = _read_json_object(install_path / ".claude-plugin" / "plugin.json", required=True)
    if (desc or {}).get("version") != expected_version:
        raise InstallError(f"installed cache plugin.json version mismatch: {(desc or {}).get('version')!r}")
    return install_path, loc_path


def _snapshot_launchers(kb_home: Path) -> dict[str, tuple[bytes, int] | None]:
    bin_dir = sulde_paths.launcher_home(kb_home) / "bin"
    return {
        name: ((t.read_bytes(), stat.S_IMODE(t.stat().st_mode))
               if os.path.lexists(t := bin_dir / name) and not is_reparse_or_symlink(t) and t.is_file() else None)
        for name in LAUNCHER_SNAPSHOT_NAMES
    }


def _restore_launchers(kb_home: Path, snap: dict[str, tuple[bytes, int] | None]) -> list[str]:
    bin_dir, errors = sulde_paths.launcher_home(kb_home) / "bin", []
    for name, record in snap.items():
        target = bin_dir / name
        try:
            target.unlink(missing_ok=True) if record is None else _atomic_write_bytes(target, record[0], record[1])
        except (OSError, InstallError) as exc:
            errors.append(f"restore launcher {name}: {exc}")
    return errors


def _reconcile_statusline(
    artifact_root: Path, kb_home: Path, settings_path: Path, *,
    skip_statusline: bool, backup_limit: int, runner: Runner, state: dict[str, bool],
) -> dict[str, Any]:
    before = claude_statusline.inspect_statusline(settings_path, kb_home, run_probe=False)
    if skip_statusline:
        return {"action": "skipped_by_flag", "before": before, "after": before}
    status = before["status"]
    configurator = artifact_root / "scripts" / "kb" / "configure-statusline.py"
    py = launcher_contract.runtime_interpreter(kb_home)
    exe = str(py) if py.is_file() else sys.executable
    if status in {"absent", "settings_missing", "stale_sulde_path"}:
        if before.get("expected_command") is None:
            if status == "stale_sulde_path":
                raise InstallError("cannot migrate stale Sulde statusLine: managed venv or launcher missing")
            return {"action": "skipped_runtime_missing", "before": before, "after": before}
        state["settings_mutated"] = True
        runner([exe, "-B", str(configurator), "--install", "--kb-home", str(kb_home), "--settings", str(settings_path), "--backup-limit", str(backup_limit)], timeout=15.0, check=True)
        runner([exe, "-B", str(configurator), "--check", "--kb-home", str(kb_home), "--settings", str(settings_path)], timeout=15.0, check=True)
        after = claude_statusline.inspect_statusline(settings_path, kb_home, run_probe=False)
        return {"action": "migrated" if status == "stale_sulde_path" else "installed", "before": before, "after": after}
    if status == "healthy":
        runner([exe, "-B", str(configurator), "--check", "--kb-home", str(kb_home), "--settings", str(settings_path)], timeout=15.0, check=True)
        return {"action": "verified_healthy", "before": before, "after": before}
    if status == "custom_preserved":
        return {"action": "custom_preserved", "before": before, "after": before}
    raise InstallError(f"statusLine verification failed closed: status={status} detail={before.get('detail')}")


def _refresh_statusline_snapshot(kb_home: Path, settings_path: Path, snapshot_root: Path, runner: Runner) -> dict[str, Any]:
    if not (kb_home / "kb.db").is_file():
        return {"attempted": False, "reason": "kb_db_missing", "runtime_root": str(snapshot_root)}
    script = snapshot_root / "scripts" / "kb" / "sulde-status.py"
    if not script.is_file():
        return {"attempted": False, "reason": "status_script_missing", "runtime_root": str(snapshot_root)}
    py = launcher_contract.runtime_interpreter(kb_home)
    exe = str(py) if py.is_file() else sys.executable
    env = {**os.environ, "SULDE_KB_HOME": str(kb_home), "SULDE_CLAUDE_SETTINGS": str(settings_path), "SULDE_NOTIFY": "off", "PYTHONDONTWRITEBYTECODE": "1"}
    env.pop("SULDE_RUNTIME_ROOT", None)
    res = runner([exe, "-B", str(script), "--home", str(kb_home), "--json"], environment=env, timeout=30.0, check=False)
    published = False
    try:
        payload = json.loads(res.stdout)
        published = bool(isinstance(payload, dict) and payload.get("statusline_snapshot_published"))
    except ValueError:
        pass
    return {"attempted": True, "runtime_root": str(snapshot_root), "returncode": res.returncode, "published": published}


def _rollback_marketplace_and_plugin(
    *, claude: str, runner: Runner, state: dict[str, bool], same_source: bool,
    prior_marketplace: dict[str, Any] | None, prior_plugin: dict[str, Any] | None, prior_scope: str,
) -> list[str]:
    if not (state["marketplace_mutated"] or state["plugin_mutated"]):
        return []
    try:
        if state["plugin_mutated"] and prior_plugin is None:
            runner([claude, "plugin", "uninstall", PLUGIN_SELECTOR], timeout=30.0, check=False)
        if state["marketplace_mutated"] and not same_source:
            runner([claude, "plugin", "marketplace", "remove", MARKETPLACE_NAME], timeout=30.0, check=False)
            if prior_marketplace is None:
                return []
            target = _marketplace_add_target(prior_marketplace)
            if target is None:
                return ["prior marketplace source is unavailable for restoration"]
            runner([claude, "plugin", "marketplace", "add", target], timeout=60.0, check=True)
            if prior_plugin is not None:
                runner([claude, "plugin", "install", PLUGIN_SELECTOR, "--scope", prior_scope], timeout=60.0, check=True)
        elif state["plugin_mutated"] and prior_plugin is not None:
            runner([claude, "plugin", "install", PLUGIN_SELECTOR, "--scope", prior_scope], timeout=60.0, check=True)
    except InstallError as exc:
        return [f"restore marketplace/plugin: {exc}"]
    return []


def _rollback_install(
    *, kb_home: Path, settings_path: Path, claude: str, runner: Runner, state: dict[str, bool],
    codex_sealed: bool, same_source: bool, launcher_snap: dict[str, tuple[bytes, int] | None] | None,
    prior_marketplace: dict[str, Any] | None, prior_plugin: dict[str, Any] | None,
    prior_scope: str, prior_settings: tuple[bytes, int] | None,
) -> tuple[str, list[str]]:
    if not any(state.values()):
        return "not_needed", []
    errors: list[str] = []
    if state["launchers_mutated"] and not codex_sealed and launcher_snap is not None:
        errors.extend(_restore_launchers(kb_home, launcher_snap))
    errors.extend(_rollback_marketplace_and_plugin(
        claude=claude, runner=runner, state=state, same_source=same_source,
        prior_marketplace=prior_marketplace, prior_plugin=prior_plugin, prior_scope=prior_scope,
    ))
    if state["settings_mutated"] or state["plugin_mutated"] or state["marketplace_mutated"]:
        try:
            settings_path.unlink(missing_ok=True) if prior_settings is None else _atomic_write_bytes(settings_path, prior_settings[0], prior_settings[1])
        except (OSError, InstallError) as exc:
            errors.append(f"restore settings.json: {exc}")
    return ("rolled_back" if not errors else "rollback_partial_failure"), errors


def dry_run(
    *, artifact_root: Path, kb_home: Path, settings_path: Path, skip_statusline: bool, source_root: Path = ROOT
) -> dict[str, Any]:
    seal = _detect_codex_seal(kb_home)
    return {
        "status": "dry-run", "writes": 0, "artifact_root": str(artifact_root),
        "plugin_version": claude_plugin_version(source_root), "kb_home": str(kb_home),
        "settings_path": str(settings_path), "skip_statusline": skip_statusline,
        "claude_statusline": claude_statusline.inspect_statusline(settings_path, kb_home, run_probe=False),
        "dual_host_launcher_plan": {
            "codex_sealed": seal["codex_sealed"],
            "agy_sealed": bool(seal.get("agy_sealed")),
            "sealed_provider": seal.get("sealed_provider"),
            "planned_action": (
                "reused_codex_sealed" if seal["codex_sealed"]
                else ("reused_agy_sealed" if seal.get("agy_sealed") else "install_or_verify_claude_launchers")
            ),
            "codex_source_root": seal["source_root"], "codex_generation": seal["generation"],
        },
        "steps": [
            "stage into temp sibling and validate via claude plugin validate",
            "run isolated pre-publish 8-hook smoke before atomic os.replace publish",
            "preflight Codex launcher seal (reuse if healthy, fail-closed if broken) or snapshot Claude launchers",
            "snapshot known_marketplaces.json, installed_plugins.json, and settings.json raw bytes",
            "update sulde marketplace, install sulde-cc@sulde, verify installPath/installLocation",
            "reconcile managed statusLine (preserve custom statusLine) and refresh statusline snapshot",
            "roll back launchers, marketplace/plugin scope, and settings.json bytes on any error",
        ],
    }


def _switch_marketplace_and_plugin(
    *, claude: str, artifact_root: Path, same_source: bool, prior_marketplace: dict[str, Any] | None,
    prior_plugin: dict[str, Any] | None, scope: str, runner: Runner, state: dict[str, bool],
) -> None:
    if same_source:
        state["marketplace_mutated"] = True
        runner([claude, "plugin", "marketplace", "update", MARKETPLACE_NAME], timeout=60.0, check=True)
        state["plugin_mutated"] = True
        if prior_plugin is not None:
            upd = runner([claude, "plugin", "update", PLUGIN_SELECTOR], timeout=60.0, check=False)
            if upd.returncode != 0:
                runner([claude, "plugin", "install", PLUGIN_SELECTOR, "--scope", scope], timeout=60.0, check=True)
        else:
            runner([claude, "plugin", "install", PLUGIN_SELECTOR, "--scope", scope], timeout=60.0, check=True)
        return
    state["marketplace_mutated"] = True
    if prior_marketplace is not None:
        runner([claude, "plugin", "marketplace", "remove", MARKETPLACE_NAME], timeout=30.0, check=True)
    runner([claude, "plugin", "marketplace", "add", str(artifact_root)], timeout=60.0, check=True)
    state["plugin_mutated"] = True
    runner([claude, "plugin", "install", PLUGIN_SELECTOR, "--scope", scope], timeout=60.0, check=True)


def _preflight_launchers(
    kb_home: Path, artifact_root: Path, runner: Runner
) -> tuple[dict[str, Any], str, dict[str, tuple[bytes, int] | None] | None, dict[str, Any] | None]:
    seal = _detect_codex_seal(kb_home)
    sealed_provider = seal.get("sealed_provider")
    if not sealed_provider:
        return seal, "already_healthy_claude", _snapshot_launchers(kb_home), None
    probe = _probe_statusline_launcher(kb_home, runner)
    if not probe["healthy"]:
        if sealed_provider == "agy":
            raise InstallError(
                f"active AGY launcher seal is broken ({probe.get('error')}); "
                "run scripts/release/install_agy_plugin.py to repair the AGY seal first",
                report={"status": "failed", "rollback_status": "not_needed", "rollback_errors": [], "artifact_root": str(artifact_root)},
            )
        raise InstallError(
            f"active Codex launcher seal is broken ({probe.get('error')}); "
            "run scripts/release/install_codex_plugin.py to repair the Codex seal first",
            report={"status": "failed", "rollback_status": "not_needed", "rollback_errors": [], "artifact_root": str(artifact_root)},
        )
    if sealed_provider == "agy":
        parity = {
            "claude_artifact_tree_sha256": None, "agy_sealed_source_root": seal["source_root"],
            "agy_sealed_generation": seal["generation"], "probe_healthy": True,
        }
        return seal, "reused_agy_sealed", None, parity
    parity = {
        "claude_artifact_tree_sha256": None, "codex_sealed_source_root": seal["source_root"],
        "codex_sealed_generation": seal["generation"], "probe_healthy": True,
    }
    return seal, "reused_codex_sealed", None, parity


def _snapshot_settings(settings_path: Path) -> tuple[bytes, int] | None:
    if not os.path.lexists(settings_path):
        return None
    try:
        raw = read_bounded_regular_bytes(settings_path, limit=claude_statusline.MAX_SETTINGS_BYTES)
        return raw, stat.S_IMODE(settings_path.lstat().st_mode)
    except (OSError, ValueError) as exc:
        raise InstallError(f"cannot read settings.json safely: {settings_path}: {exc}") from exc


def install(
    *, artifact_root: Path, kb_home: Path, settings_path: Path, claude: str = DEFAULT_CLAUDE_EXECUTABLE,
    skip_statusline: bool = False, backup_limit: int = 5, task_dispatch: str = "auto",
    runner: Runner = run_command, source_root: Path = ROOT,
) -> dict[str, Any]:
    kb_home = kb_home.expanduser().resolve(strict=False)
    settings_path, artifact_root = claude_statusline.lexical_path(settings_path), claude_statusline.lexical_path(artifact_root)
    try:
        claude_statusline.assert_safe_settings_path(settings_path)
    except claude_statusline.ConfigError as exc:
        raise InstallError(str(exc)) from exc
    prior_settings = _snapshot_settings(settings_path)
    version = claude_plugin_version(source_root)
    seal, launchers_action, launcher_snap, parity = _preflight_launchers(kb_home, artifact_root, runner)
    artifact_action, staged_digest, smoke_report = _stage_and_publish(
        artifact_root, claude=claude, runner=runner, source_root=source_root, task_dispatch=task_dispatch,
    )
    if parity is not None:
        parity["claude_artifact_tree_sha256"] = staged_digest
    codex_sealed = bool(seal["codex_sealed"] or seal.get("agy_sealed"))
    plugins_dir = settings_path.parent / "plugins"
    prior_known = _read_json_object(plugins_dir / "known_marketplaces.json") or {}
    prior_marketplace = prior_known.get(MARKETPLACE_NAME) if isinstance(prior_known.get(MARKETPLACE_NAME), dict) else None
    prior_plugin = _extract_plugin_entry(_read_json_object(plugins_dir / "installed_plugins.json"))
    prior_scope = str((prior_plugin or {}).get("scope") or "user")
    same_source = _same_directory_source(prior_marketplace, artifact_root)
    state = {"launchers_mutated": False, "marketplace_mutated": False, "plugin_mutated": False, "settings_mutated": False}
    try:
        if not codex_sealed and not launcher_contract.verify_installation(kb_home, expected_source_root=artifact_root)["healthy"]:
            state["launchers_mutated"] = True
            launcher_contract.install_launchers(kb_home, artifact_root)
            verified = launcher_contract.verify_installation(kb_home, expected_source_root=artifact_root)
            if not verified["healthy"]:
                raise InstallError("Claude launcher verification failed: " + "; ".join(verified["issues"]))
            launchers_action = "installed_claude"
        _switch_marketplace_and_plugin(
            claude=claude, artifact_root=artifact_root, same_source=same_source, prior_marketplace=prior_marketplace,
            prior_plugin=prior_plugin, scope=prior_scope, runner=runner, state=state,
        )
        install_path, market_loc = _verify_claude_registry(plugins_dir, artifact_root, version)
        statusline_result = _reconcile_statusline(
            artifact_root, kb_home, settings_path, skip_statusline=skip_statusline,
            backup_limit=backup_limit, runner=runner, state=state,
        )
        snapshot_root = (
            Path(seal["source_root"])
            if launchers_action in {"reused_codex_sealed", "reused_agy_sealed"} and seal["source_root"]
            else artifact_root
        )
        snapshot_refresh = _refresh_statusline_snapshot(kb_home, settings_path, snapshot_root, runner)
        return {
            "status": "installed_verified", "artifact_root": str(artifact_root.resolve()), "artifact_action": artifact_action,
            "artifact_tree_sha256": staged_digest, "plugin_version": version, "installed_path": str(install_path),
            "marketplace_location": str(market_loc), "scope": prior_scope, "hook_smoke": smoke_report,
            "launchers_action": launchers_action, "claude_runtime_parity": parity, "statusline": statusline_result,
            "snapshot_refresh": snapshot_refresh, "kb_initialized": (kb_home / "kb.db").is_file(),
        }
    except Exception as error:
        rb_status, rb_errors = _rollback_install(
            kb_home=kb_home, settings_path=settings_path, claude=claude, runner=runner, state=state,
            codex_sealed=codex_sealed, same_source=same_source, launcher_snap=launcher_snap,
            prior_marketplace=prior_marketplace, prior_plugin=prior_plugin, prior_scope=prior_scope, prior_settings=prior_settings,
        )
        report = {"status": "failed", "error": str(error), "rollback_status": rb_status, "rollback_errors": rb_errors, "artifact_root": str(artifact_root)}
        raise InstallError(f"{error} (rollback={rb_status})", report=report) from error


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("--artifact-root", "--kb-home", "--settings"):
        parser.add_argument(flag, type=Path)
    parser.add_argument("--claude", default=DEFAULT_CLAUDE_EXECUTABLE)
    for flag in ("--dry-run", "--json", "--skip-statusline"):
        parser.add_argument(flag, action="store_true")
    parser.add_argument("--backup-limit", type=int, default=claude_statusline.DEFAULT_BACKUP_LIMIT)
    parser.add_argument("--task-dispatch", choices=("auto", "on", "off"), default="auto")
    return parser


def main(argv: list[str] | None = None) -> int:
    configure_utf8_stdio()
    args = _parser().parse_args(argv)
    if args.backup_limit < 0:
        print("SULDE CLAUDE INSTALL: FAIL: --backup-limit must be non-negative", file=sys.stderr)
        return 2
    kb_home = args.kb_home.expanduser().resolve(strict=False) if args.kb_home else claude_statusline.default_kb_home()
    settings_path = claude_statusline.lexical_path(args.settings) if args.settings else claude_statusline.default_settings_path()
    artifact_root = claude_statusline.lexical_path(args.artifact_root) if args.artifact_root else default_artifact_root()
    try:
        result = (
            dry_run(artifact_root=artifact_root, kb_home=kb_home, settings_path=settings_path, skip_statusline=args.skip_statusline)
            if args.dry_run else install(
                artifact_root=artifact_root, kb_home=kb_home, settings_path=settings_path,
                claude=args.claude, skip_statusline=args.skip_statusline, backup_limit=args.backup_limit,
                task_dispatch=args.task_dispatch,
            )
        )
    except InstallError as exc:
        if args.json:
            print(json.dumps(exc.report or {"status": "failed", "error": str(exc), "rollback_status": "not_needed", "rollback_errors": []}, ensure_ascii=False))
        else:
            print(f"SULDE CLAUDE INSTALL: FAIL: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=None if args.json else 2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
