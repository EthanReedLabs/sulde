#!/usr/bin/env python3
"""Shared Claude Code statusLine configuration, security guards, and diagnostics."""

from __future__ import annotations

from datetime import datetime, timezone
import json, os, re, stat, subprocess, sys, tempfile, time
from pathlib import Path
from typing import Any

import command_template
import sulde_paths
from sulde.platform.path_guard import has_symlink_ancestor, is_reparse_or_symlink

SCHEMA = "sulde-claude-statusline-wiring-v1"
STATUS_LAUNCHER = Path("bin") / "sulde-statusline.py"
SETTINGS_ENV = "SULDE_CLAUDE_SETTINGS"
DEFAULT_BACKUP_LIMIT = 5
MAX_SETTINGS_BYTES = 1024 * 1024
MISSING = object()
_PYTHON_BASENAME_RE = re.compile(r"^python(?:\d+(?:\.\d+)*)?w?(?:\.exe)?$", re.IGNORECASE)
_TRUTHY_ENV = frozenset({"1", "true", "yes", "on"})
_ATTENTION_STATUSES = frozenset({"stale_sulde_path", "probe_failed", "settings_invalid", "settings_unsafe"})


class ConfigError(RuntimeError):
    """An expected, user-actionable configuration failure."""


def lexical_path(value: str | os.PathLike[str]) -> Path: return Path(os.path.abspath(os.path.expanduser(os.fspath(value))))
def default_kb_home() -> Path: return sulde_paths.kb_home().expanduser().resolve(strict=False)

def default_settings_path() -> Path:
    if (configured := os.environ.get(SETTINGS_ENV)) and configured.strip():
        return lexical_path(configured)
    if (claude_dir := os.environ.get("CLAUDE_CONFIG_DIR")) and claude_dir.strip():
        return lexical_path(Path(claude_dir) / "settings.json")
    return lexical_path(Path.home() / ".claude" / "settings.json")

def _unsafe_ancestor(candidate: Path) -> bool:
    for root in [lexical_path(tempfile.gettempdir())] + ([] if os.name == "nt" else [Path("/tmp"), Path("/var/tmp")]):
        try:
            rel = candidate.relative_to(root)
        except ValueError:
            continue
        return is_reparse_or_symlink(candidate) if not rel.parts else has_symlink_ancestor(candidate, stop_at=(root / rel.parts[0] if is_reparse_or_symlink(root) else root))
    home = lexical_path(Path.home())
    return has_symlink_ancestor(candidate, stop_at=home if candidate.is_relative_to(home) else None)

def assert_safe_settings_path(path: Path) -> Path:
    candidate = lexical_path(path)
    if is_reparse_or_symlink(candidate) or _unsafe_ancestor(candidate):
        raise ConfigError(f"refusing symlink or reparse settings path: {candidate}")
    return candidate

def resolve_runtime(kb_home: Path, python_override: str | None = None) -> tuple[Path, Path]:
    resolved_kb = kb_home.expanduser().resolve(strict=False)
    python_path = Path(python_override).expanduser().resolve(strict=False) if python_override else resolved_kb / ("venv/Scripts/python.exe" if os.name == "nt" else "venv/bin/python")
    launcher_path = sulde_paths.launcher_home(resolved_kb) / STATUS_LAUNCHER
    if missing := [str(p) for p in (python_path, launcher_path) if not p.is_file()]:
        raise ConfigError("required status-line runtime file is missing: " + ", ".join(missing))
    if os.name != "nt" and not os.access(python_path, os.X_OK):
        raise ConfigError(f"venv Python is not executable: {python_path}")
    return python_path, launcher_path

def quote_path(path: Path, *, os_name: str | None = None) -> str:
    value = str(path)
    if (os.name if os_name is None else os_name) != "nt":
        value = value.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
    return f'"{value}"'

def desired_status_line(python_path: Path, launcher_path: Path) -> dict[str, str]: return {"type": "command", "command": f"{quote_path(python_path)} {quote_path(launcher_path)}"}

def is_sulde_status_line(value: Any, *, os_name: str | None = None) -> bool:
    if not isinstance(value, dict) or value.get("type") != "command":
        return False
    command = value.get("command")
    if not isinstance(command, str) or not command.strip() or "\x00" in command or command_template.has_unquoted_shell_control(command):
        return False
    try:
        tokens = command_template.split_command_template(command, os_name=os_name)
    except ValueError:
        return False
    is_launcher = lambda t: t.replace("\\", "/").lower().endswith("/bin/sulde-statusline.py")
    is_python = lambda t: bool(_PYTHON_BASENAME_RE.fullmatch(t.replace("\\", "/").rsplit("/", 1)[-1]))
    if len(tokens) == 1:
        return is_launcher(tokens[0])
    if len(tokens) == 2:
        return (is_launcher(tokens[0]) and tokens[1] == "--statusline") or (is_python(tokens[0]) and is_launcher(tokens[1]))
    return len(tokens) == 3 and is_python(tokens[0]) and is_launcher(tokens[1]) and tokens[2] == "--statusline"

def _read_bounded_json(path: Path, *, limit: int = MAX_SETTINGS_BYTES, label: str = "settings") -> tuple[dict[str, Any], bytes | None]:
    safe = assert_safe_settings_path(path)
    if not os.path.lexists(safe):
        return {}, None
    if os.path.isdir(safe):
        raise ConfigError(f"{label} path is not a file: {safe}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0) | (0 if os.name == "nt" else os.O_NONBLOCK)
    try:
        fd = os.open(safe, flags)
    except FileNotFoundError:
        return {}, None
    except OSError as exc:
        raise ConfigError(f"{label} path cannot be opened safely: {safe}: {exc}") from exc
    try:
        with os.fdopen(fd, "rb") as handle:
            st = os.fstat(handle.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise ConfigError(f"{label} path is not a file: {safe}")
            if st.st_size > limit:
                raise ConfigError(f"{label} file exceeds {limit} bytes: {safe}")
            raw = handle.read(limit + 1)
    except OSError as exc:
        raise ConfigError(f"{label} file could not be read: {safe}: {exc}") from exc
    if len(raw) > limit:
        raise ConfigError(f"{label} file exceeds {limit} bytes: {safe}")
    try:
        parsed = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ConfigError(f"{label} file is not valid UTF-8 JSON: {safe}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ConfigError(f"{label} JSON root must be an object: {safe}")
    return parsed, raw

def read_settings(path: Path) -> tuple[dict[str, Any], bytes | None]: return _read_bounded_json(path, label="settings")
def serialized(settings: dict[str, Any]) -> str: return json.dumps(settings, ensure_ascii=False, indent=2) + "\n"
def backup_path(path: Path) -> Path:
    stamp, suffix = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ"), 1
    candidate = path.with_name(f"{path.name}.{stamp}.bak")
    while os.path.lexists(candidate):
        candidate, suffix = path.with_name(f"{path.name}.{stamp}.{suffix}.bak"), suffix + 1
    return candidate

def prune_generated_backups(path: Path, limit: int) -> None:
    if limit == 0:
        return
    pat = re.compile(rf"^{re.escape(path.name)}\.(?P<stamp>\d{{8}}T\d{{6}}\.\d{{6}}Z)(?:\.(?P<suffix>[1-9]\d*))?\.bak$")
    matches = [(m.group("stamp"), int(m.group("suffix") or 0), c) for c in path.parent.iterdir() if not is_reparse_or_symlink(c) and (m := pat.fullmatch(c.name)) and c.is_file()]
    for _, _, candidate in sorted(matches, key=lambda item: (item[0], item[1]), reverse=True)[limit:]:
        candidate.unlink()

def _write_backup(safe: Path, original: bytes, original_mode: int | None) -> Path:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    for _ in range(8):
        candidate = backup_path(safe)
        try:
            backup_fd = os.open(candidate, flags, 0o600)
        except FileExistsError:
            continue
        with os.fdopen(backup_fd, "wb") as handle:
            handle.write(original); handle.flush(); os.fsync(handle.fileno())
        if original_mode is not None and os.name != "nt":
            os.chmod(candidate, original_mode)
        return candidate
    raise ConfigError(f"could not allocate unique backup file for: {safe}")

def atomic_write(path: Path, content: str, original: bytes | None, backup_limit: int = DEFAULT_BACKUP_LIMIT) -> Path | None:
    safe = assert_safe_settings_path(path)
    safe.parent.mkdir(parents=True, exist_ok=True)
    safe = assert_safe_settings_path(safe)
    backup, original_mode = None, None
    if original is not None:
        if os.path.lexists(safe) and not is_reparse_or_symlink(safe):
            original_mode = stat.S_IMODE(safe.lstat().st_mode)
        backup = _write_backup(safe, original, original_mode)
    fd, tmp_name = tempfile.mkstemp(dir=safe.parent, prefix=f".{safe.name}.", suffix=".tmp", text=True)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content); handle.flush(); os.fsync(handle.fileno())
        if original_mode is not None:
            os.chmod(tmp_path, original_mode)
        assert_safe_settings_path(safe)
        os.replace(tmp_path, safe)
        prune_generated_backups(safe, backup_limit)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return backup

def _run_launcher_once(command: list[str], started: float, timeout: float) -> tuple[str, float]:
    if (remaining := timeout - (time.perf_counter() - started)) <= 0:
        raise ConfigError("status command check timed out")
    try:
        completed = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=remaining, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ConfigError(f"status command could not run: {exc}") from exc
    elapsed_ms, output = (time.perf_counter() - started) * 1000, completed.stdout.strip()
    if completed.returncode != 0:
        raise ConfigError(f"status command exited {completed.returncode} after {elapsed_ms:.1f} ms: {completed.stderr.strip()}")
    if not output:
        raise ConfigError(f"status command produced empty output after {elapsed_ms:.1f} ms")
    return output, elapsed_ms

def run_statusline_check(python_path: Path, launcher_path: Path, *, timeout: float = 3.0) -> dict[str, Any]:
    started = time.perf_counter()
    probe_raw, _ = _run_launcher_once([str(python_path), str(launcher_path), "--sulde-launcher-probe"], started, timeout)
    try:
        probe = json.loads(probe_raw)
    except ValueError as exc:
        raise ConfigError("status launcher probe did not return valid JSON") from exc
    if not isinstance(probe, dict) or probe.get("healthy") is not True or probe.get("launcher") != "sulde-statusline.py":
        raise ConfigError("status launcher probe did not confirm healthy wiring")
    output, elapsed_ms = _run_launcher_once([str(python_path), str(launcher_path)], started, timeout)
    return {"probe": probe, "output": output, "elapsed_ms": elapsed_ms}

def _is_claude_plugin_installed(settings_dir: Path, settings_obj: dict[str, Any] | None) -> bool:
    if isinstance(enabled := (settings_obj.get("enabledPlugins") if isinstance(settings_obj, dict) else None), dict) and enabled.get("sulde-cc@sulde") is True:
        return True
    try:
        payload, raw = _read_bounded_json(settings_dir / "plugins" / "installed_plugins.json", label="installed_plugins")
    except ConfigError:
        return False
    plugins = payload.get("plugins") if raw is not None else None
    return bool(plugins.get("sulde-cc@sulde")) if isinstance(plugins, dict) else bool(raw is not None and payload.get("sulde-cc@sulde"))

def _report(status: str, kb_home: Path, settings_path: Path | None, **extra: Any) -> dict[str, Any]:
    return {
        "schema": SCHEMA, "status": status, "needs_attention": status in _ATTENTION_STATUSES,
        "is_sulde_managed": False, "claude_plugin_installed": False,
        "settings_path": str(settings_path) if settings_path is not None else None,
        "kb_home": str(kb_home), "expected_command": None, "actual_command": None,
        "repair_command": None, "detail": None, "probe_executed": False, "probe": None, **extra,
    }

def inspect_statusline(settings_path: Path, kb_home: Path, *, python_override: str | None = None, run_probe: bool = False, timeout: float = 3.0) -> dict[str, Any]:
    resolved_kb, lex_settings = kb_home.expanduser().resolve(strict=False), lexical_path(settings_path)
    python_path = launcher_path = wanted = runtime_error = None
    try:
        python_path, launcher_path = resolve_runtime(resolved_kb, python_override)
        wanted = desired_status_line(python_path, launcher_path)
    except ConfigError as exc:
        runtime_error = str(exc)
    py_repair = python_path or Path(sys.executable).expanduser().resolve(strict=False)
    repair_cmd = f"{quote_path(py_repair)} -B {quote_path(Path(__file__).resolve().with_name('configure-statusline.py'))} --install --kb-home {quote_path(resolved_kb)}"
    emit = lambda st, sp, **kw: _report(st, resolved_kb, sp, expected_command=wanted["command"] if wanted else None, repair_command=repair_cmd, **kw)
    try:
        safe = assert_safe_settings_path(lex_settings)
    except ConfigError as exc:
        return emit("settings_unsafe", lex_settings, detail=str(exc))
    if not os.path.lexists(safe):
        return emit("settings_missing", safe, claude_plugin_installed=_is_claude_plugin_installed(safe.parent, None))
    try:
        settings, _ = read_settings(safe)
    except ConfigError as exc:
        return emit("settings_invalid", safe, claude_plugin_installed=_is_claude_plugin_installed(safe.parent, None), detail=str(exc))
    installed, current = _is_claude_plugin_installed(safe.parent, settings), settings.get("statusLine", MISSING)
    actual_cmd = current.get("command") if isinstance(current, dict) and isinstance(current.get("command"), str) else None
    if current is MISSING:
        return emit("absent", safe, claude_plugin_installed=installed)
    if not is_sulde_status_line(current):
        return emit("custom_preserved", safe, claude_plugin_installed=installed, actual_command=actual_cmd)
    mkw = dict(is_sulde_managed=True, claude_plugin_installed=installed, actual_command=actual_cmd)
    if wanted is None or python_path is None or launcher_path is None:
        return emit("runtime_missing", safe, detail=runtime_error, **mkw)
    if current != wanted:
        return emit("stale_sulde_path", safe, **mkw)
    if not run_probe:
        return emit("healthy", safe, **mkw)
    try:
        checked = run_statusline_check(python_path, launcher_path, timeout=timeout)
    except ConfigError as exc:
        return emit("probe_failed", safe, detail=str(exc), probe_executed=True, **mkw)
    return emit("healthy", safe, probe_executed=True, probe=checked["probe"], **mkw)

def observe_claude_statusline(kb_home: Path, *, run_probe: bool = False, timeout: float = 3.0, python_override: str | None = None) -> dict[str, Any]:
    resolved_kb, target = kb_home.expanduser().resolve(strict=False), None
    if (explicit := os.environ.get(SETTINGS_ENV)) and explicit.strip():
        target = lexical_path(explicit)
    elif (claude_dir := os.environ.get("CLAUDE_CONFIG_DIR")) and claude_dir.strip():
        target = lexical_path(Path(claude_dir) / "settings.json")
    elif os.environ.get("SULDE_TEST_MODE", "").strip().lower() not in _TRUTHY_ENV and resolved_kb.resolve(strict=False) == (Path.home() / ".sulde" / "data" / "kb").expanduser().resolve(strict=False):
        target = lexical_path(Path.home() / ".claude" / "settings.json")
    if target is None:
        return _report("unobserved_isolated_home", resolved_kb, None, detail="isolated kb_home or test mode without explicit Claude settings override")
    return inspect_statusline(target, resolved_kb, python_override=python_override, run_probe=run_probe, timeout=timeout)

_ELIGIBLE_STATUS_DEPLOYMENT_STATES = frozenset({"installed_live_unverified", "active", "generation_verified"})
_DELIVERY_GENERATION_NAME = "generation.json"
_DEPLOYMENT_GENERATION_NAME = "deployment-generation.json"

def _is_installed_claude_runtime(root: Path) -> bool:
    candidate = root.expanduser().resolve(strict=False)
    return (
        (candidate / ".claude-plugin" / "plugin.json").is_file()
        and not (candidate.parent / ".codex-plugin" / _DELIVERY_GENERATION_NAME).is_file()
        and not (candidate / ".git").exists()
    )

def _is_installed_agy_runtime(root: Path) -> bool:
    candidate = root.expanduser().resolve(strict=False)
    parts = [part.lower() for part in candidate.parts]
    if ".gemini" in parts and "plugins" in parts and candidate.name.lower() == "runtime":
        return True
    return (candidate.parent / ".antigravity-plugin" / _DELIVERY_GENERATION_NAME).is_file()

def _read_protected_deployment(path: Path) -> dict[str, Any] | None:
    if is_reparse_or_symlink(path):
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0) | (0 if os.name == "nt" else os.O_NONBLOCK)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as handle:
            st = os.fstat(handle.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_SETTINGS_BYTES:
                return None
            if os.name != "nt" and (stat.S_IMODE(st.st_mode) & 0o077 or st.st_uid != os.geteuid()):
                return None
            payload = json.loads(handle.read(MAX_SETTINGS_BYTES + 1).decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    return payload if type(payload) is dict else None

def expected_source_root_for_status(home: Path, runtime_root: Path) -> Path:
    """Resolve the active Codex/AGY sealed runtime owner when observing from an installed Claude or AGY cache."""
    is_claude = _is_installed_claude_runtime(runtime_root)
    is_agy = _is_installed_agy_runtime(runtime_root)
    if not (is_claude or is_agy):
        return runtime_root
    deployment = _read_protected_deployment(home.expanduser() / _DEPLOYMENT_GENERATION_NAME)
    if deployment is not None and deployment.get("provider") == "codex" and str(deployment.get("status") or "") in _ELIGIBLE_STATUS_DEPLOYMENT_STATES:
        raw_root = str(deployment.get("runtime_root") or "").strip()
        if raw_root:
            try:
                codex_root = Path(raw_root).expanduser().resolve(strict=True)
            except (OSError, RuntimeError, ValueError):
                codex_root = None
            if codex_root is not None and codex_root.is_dir() and (codex_root.parent / ".codex-plugin" / _DELIVERY_GENERATION_NAME).is_file():
                return codex_root
    if is_agy:
        return runtime_root
    agy_root = (Path.home() / ".gemini" / "config" / "plugins" / "sulde" / "runtime")
    try:
        resolved_agy = agy_root.resolve(strict=True)
        if resolved_agy.is_dir() and (resolved_agy.parent / ".antigravity-plugin" / _DELIVERY_GENERATION_NAME).is_file():
            return resolved_agy
    except (OSError, RuntimeError, ValueError):
        pass
    return runtime_root
