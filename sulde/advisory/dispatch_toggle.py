"""Three-layer native task dispatch differential toggle (stdlib-only, <=1ms)."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile
from typing import Any, Iterable, Iterator, Mapping

try:
    from sulde.platform.path_guard import (
        has_symlink_ancestor as _has_symlink_ancestor,
        is_reparse_or_symlink as _is_reparse_or_symlink,
        open_regular_lock as _open_regular_lock,
        read_bounded_regular_bytes as _read_bounded_regular_bytes,
    )
except ImportError:
    def _is_reparse_or_symlink(path: Path) -> bool:
        try:
            return path.is_symlink()
        except OSError:
            return True

    def _has_symlink_ancestor(path: Path, *, stop_at: Path | None = None) -> bool:
        cur = path
        while True:
            if _is_reparse_or_symlink(cur):
                return True
            if stop_at is not None and cur == stop_at:
                return False
            parent = cur.parent
            if parent == cur:
                return False
            cur = parent

    def _open_regular_lock(lock_path: Path, *, stop_at: Path | None = None):
        lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if _is_reparse_or_symlink(lock_path):
            raise OSError(f"unsafe lock path: {lock_path}")
        return lock_path.open("a+b")

    def _read_bounded_regular_bytes(
        path: Path, *, limit: int, stop_at: Path | None = None
    ) -> bytes:
        if _is_reparse_or_symlink(path):
            raise OSError(f"unsafe path: {path}")
        meta = path.lstat()
        if not stat.S_ISREG(meta.st_mode) or meta.st_size > limit:
            raise OSError(f"unbounded or non-regular file: {path}")
        raw = path.read_bytes()
        if len(raw) > limit:
            raise OSError(f"file exceeds size limit: {path}")
        return raw


SCHEMA = "sulde-host-features-v1"
SCHEMA_VERSION = 1
HOST_FEATURES_FILENAME = "host-features.json"
ENV_VAR = "SULDE_TASK_DISPATCH"
VALID_HOSTS = frozenset({"claude", "codex", "agy"})
TASK_DISPATCH_SKILLS = frozenset({
    "writing-task-md",
    "dispatch-task",
    "dispatch-parallel-task",
    "assign",
    "parallel-dev",
    "handoff",
    "handoff-code-review",
    "codex-preflight-scaffold",
})

MAX_YAML_BYTES = 65536
MAX_JSON_BYTES = 16384
_MAX_WALK_DEPTH = 64

_ENV_TRUE = frozenset({"1", "true", "on"})
_ENV_FALSE = frozenset({"0", "false", "off"})

_AGY_ENV_MARKERS = (
    "ANTIGRAVITY_AGENT",
    "ANTIGRAVITY_CONVERSATION_ID",
    "ANTIGRAVITY_TRAJECTORY_ID",
    "ANTIGRAVITY_LS_ADDRESS",
    "AGY",
)
_CODEX_ENV_MARKERS = ("CODEX_THREAD_ID", "CODEX_CI")
_CLAUDE_ENV_MARKERS = (
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_SESSION_ID",
    "CLAUDE_PROJECT_DIR",
    "CLAUDE_CONVERSATION_ID",
    "CLAUDE_CODE_SESSION_ID",
)


def resolve_sulde_home(
    sulde_home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Resolve lexical Sulde home (preserving symlinks/junctions for guard checks)."""
    if sulde_home is not None:
        return Path(sulde_home).expanduser()
    active_env = os.environ if env is None else env
    raw = str(active_env.get("SULDE_HOME") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".sulde"


def host_features_path(
    sulde_home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    return resolve_sulde_home(sulde_home=sulde_home, env=env) / HOST_FEATURES_FILENAME


def infer_host(
    host: str | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """Resolve host: explicit arg > SULDE_HOST_PROVIDER > native markers > unknown."""
    if isinstance(host, str):
        norm = host.strip().lower()
        if norm in VALID_HOSTS:
            return norm
    active_env = os.environ if env is None else env
    provider = str(active_env.get("SULDE_HOST_PROVIDER") or "").strip().lower()
    if provider in VALID_HOSTS:
        return provider
    if any(str(active_env.get(k) or "").strip() for k in _AGY_ENV_MARKERS):
        return "agy"
    if any(str(active_env.get(k) or "").strip() for k in _CODEX_ENV_MARKERS):
        return "codex"
    if any(str(active_env.get(k) or "").strip() for k in _CLAUDE_ENV_MARKERS):
        return "claude"
    return "unknown"


def _strip_yaml_comment(line: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if in_double:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            continue
        if in_single:
            if ch == "'":
                in_single = False
            continue
        if ch == '"':
            in_double = True
        elif ch == "'":
            in_single = True
        elif ch == "#" and (idx == 0 or line[idx - 1].isspace()):
            return line[:idx]
    return line


def _parse_yaml_bool_scalar(raw: str) -> tuple[str, bool | None]:
    token = raw.strip()
    if not token or token[0] in ("'", '"'):
        return "invalid", None
    lowered = token.lower()
    if lowered == "true":
        return "valid", True
    if lowered == "false":
        return "valid", False
    return "invalid", None


def _split_flow_entries(inner: str) -> list[str]:
    entries: list[str] = []
    start = 0
    depth = 0
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(inner):
        if in_double:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            continue
        if in_single:
            if ch == "'":
                in_single = False
            continue
        if ch == '"':
            in_double = True
        elif ch == "'":
            in_single = True
        elif ch in "{[":
            depth += 1
        elif ch in "}]":
            depth = max(0, depth - 1)
        elif ch == "," and depth == 0:
            entries.append(inner[start:idx])
            start = idx + 1
    entries.append(inner[start:])
    return entries


def _parse_flow_features(rest: str) -> tuple[str, bool | None]:
    inner = rest[1:-1].strip()
    if not inner:
        return "absent", None
    for item in _split_flow_entries(inner):
        key, sep, val = item.partition(":")
        if not sep:
            continue
        cleaned_key = key.strip()
        if cleaned_key in ("task_dispatch", '"task_dispatch"', "'task_dispatch'"):
            return _parse_yaml_bool_scalar(val)
    return "absent", None


def parse_project_task_dispatch_yaml(text: str) -> tuple[str, bool | None]:
    """Extract features.task_dispatch using a strict pure-stdlib YAML state machine."""
    normalized = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    in_features = False
    child_indent: int | None = None
    for raw_line in normalized.split("\n"):
        clean = _strip_yaml_comment(raw_line).rstrip()
        if not clean.strip():
            continue
        indent = len(clean) - len(clean.lstrip(" "))
        stripped = clean.lstrip(" ")
        if indent == 0:
            in_features = False
            child_indent = None
            if stripped.startswith("features:"):
                rest = stripped[len("features:") :].strip()
                if not rest:
                    in_features = True
                elif rest.startswith("{") and rest.endswith("}"):
                    return _parse_flow_features(rest)
            continue
        if not in_features:
            continue
        if child_indent is None:
            child_indent = indent
        if indent != child_indent:
            continue
        key, sep, val = stripped.partition(":")
        if sep and key.strip() in ("task_dispatch", '"task_dispatch"', "'task_dispatch'"):
            return _parse_yaml_bool_scalar(val)
    return "absent", None


def _read_project_task_dispatch(
    *,
    cwd: Path | str | None = None,
    project_config: Mapping[str, Any] | None = None,
) -> tuple[str, bool | None]:
    if project_config is not None:
        features = project_config.get("features") if isinstance(project_config, Mapping) else None
        if isinstance(features, Mapping) and "task_dispatch" in features:
            raw = features["task_dispatch"]
            if type(raw) is bool:
                return "valid", raw
            return "invalid", None
        return "absent", None

    start = Path(cwd) if cwd is not None else Path.cwd()
    cur = start.expanduser()
    for _ in range(_MAX_WALK_DEPTH):
        if _is_reparse_or_symlink(cur):
            return "absent", None
        cfg = cur / ".sulde-config.yaml"
        if os.path.lexists(cfg):
            if _is_reparse_or_symlink(cfg) or _has_symlink_ancestor(cfg):
                return "absent", None
            try:
                raw_bytes = _read_bounded_regular_bytes(cfg, limit=MAX_YAML_BYTES)
                return parse_project_task_dispatch_yaml(raw_bytes.decode("utf-8"))
            except (OSError, UnicodeDecodeError):
                return "invalid", None
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return "absent", None


def _empty_host_features() -> dict[str, Any]:
    return {"schema": SCHEMA, "schema_version": SCHEMA_VERSION, "hosts": {}}


def _validate_host_features_payload(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    if payload.get("schema") != SCHEMA or payload.get("schema_version") != SCHEMA_VERSION:
        return False
    hosts = payload.get("hosts")
    if not isinstance(hosts, dict):
        return False
    for key, entry in hosts.items():
        if key not in VALID_HOSTS or not isinstance(entry, dict):
            return False
        if "task_dispatch" in entry and type(entry["task_dispatch"]) is not bool:
            return False
    return True


def read_host_features(
    sulde_home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[dict[str, Any], str]:
    """Read Layer-3 host-features.json. Returns (payload, 'ok'|'absent'|'corrupt')."""
    path = host_features_path(sulde_home=sulde_home, env=env)
    if _is_reparse_or_symlink(path.parent) or _has_symlink_ancestor(path.parent):
        return _empty_host_features(), "corrupt"
    if not os.path.lexists(path):
        return _empty_host_features(), "absent"
    if _is_reparse_or_symlink(path):
        return _empty_host_features(), "corrupt"
    try:
        raw = _read_bounded_regular_bytes(path, limit=MAX_JSON_BYTES)
        payload = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return _empty_host_features(), "corrupt"
    if not _validate_host_features_payload(payload):
        return _empty_host_features(), "corrupt"
    return payload, "ok"


@contextmanager
def _advisory_lock(lock_path: Path) -> Iterator[None]:
    handle = _open_regular_lock(lock_path)
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    if _is_reparse_or_symlink(path) or _is_reparse_or_symlink(path.parent) or _has_symlink_ancestor(path.parent):
        raise OSError(f"refusing symlink or reparse path: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    if _is_reparse_or_symlink(path.parent) or _has_symlink_ancestor(path.parent):
        raise OSError(f"refusing symlink or reparse parent: {path.parent}")
    content = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _backup_corrupt_if_needed(path: Path) -> None:
    if not os.path.lexists(path) or _is_reparse_or_symlink(path):
        return
    try:
        raw = _read_bounded_regular_bytes(path, limit=MAX_JSON_BYTES)
        parsed = json.loads(raw.decode("utf-8"))
        if _validate_host_features_payload(parsed):
            return
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        pass
    backup = path.with_name(f"{path.name}.corrupt.bak")
    if not _is_reparse_or_symlink(backup):
        shutil.copy2(path, backup)


def write_host_features(
    data: dict[str, Any],
    *,
    sulde_home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    if not _validate_host_features_payload(data):
        raise ValueError("invalid host-features payload schema")
    target = host_features_path(sulde_home=sulde_home, env=env)
    if _is_reparse_or_symlink(target.parent) or _has_symlink_ancestor(target.parent):
        raise OSError(f"refusing symlink or reparse sulde_home: {target.parent}")
    lock_path = target.with_name(f"{target.name}.lock")
    with _advisory_lock(lock_path):
        _backup_corrupt_if_needed(target)
        _atomic_write_json(target, data)
    return target


def set_host_task_dispatch(
    host: str,
    enabled: bool,
    *,
    sulde_home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    updated_by: str = "configure-global",
) -> dict[str, Any]:
    norm_host = host.strip().lower() if isinstance(host, str) else ""
    if norm_host not in VALID_HOSTS:
        raise ValueError(f"unsupported host: {host!r}")
    if type(enabled) is not bool:
        raise ValueError("enabled must be a bool")
    target = host_features_path(sulde_home=sulde_home, env=env)
    if _is_reparse_or_symlink(target.parent) or _has_symlink_ancestor(target.parent):
        raise OSError(f"refusing symlink or reparse sulde_home: {target.parent}")
    lock_path = target.with_name(f"{target.name}.lock")
    with _advisory_lock(lock_path):
        _backup_corrupt_if_needed(target)
        current, status = read_host_features(sulde_home=sulde_home, env=env)
        payload = current if status == "ok" else _empty_host_features()
        hosts = dict(payload.get("hosts", {}))
        hosts[norm_host] = {
            "task_dispatch": enabled,
            "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "updated_by": updated_by,
        }
        updated = {"schema": SCHEMA, "schema_version": SCHEMA_VERSION, "hosts": hosts}
        _atomic_write_json(target, updated)
    return updated


def resolve_host_dispatch_enabled(
    host: str,
    *,
    sulde_home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Read Layer-3 host-features.json ONLY (default True)."""
    norm_host = host.strip().lower() if isinstance(host, str) else ""
    if norm_host not in VALID_HOSTS:
        return True
    payload, status = read_host_features(sulde_home=sulde_home, env=env)
    if status != "ok":
        return True
    entry = payload["hosts"].get(norm_host)
    if isinstance(entry, dict) and type(entry.get("task_dispatch")) is bool:
        return entry["task_dispatch"]
    return True


def resolve_task_dispatch(
    *,
    host: str | None = None,
    cwd: Path | str | None = None,
    project_config: Mapping[str, Any] | None = None,
    sulde_home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Resolve effective task_dispatch via 3-layer precedence: env > project > host > default."""
    active_env = os.environ if env is None else env
    resolved_host = infer_host(host=host, env=active_env)
    prefix = ""

    raw_env = active_env.get(ENV_VAR)
    if raw_env is not None and raw_env.strip():
        token = raw_env.strip().lower()
        if token in _ENV_TRUE:
            return {"enabled": True, "source": f"env:{ENV_VAR}", "layer": "env", "host": resolved_host, "reason": "env_enabled"}
        if token in _ENV_FALSE:
            return {"enabled": False, "source": f"env:{ENV_VAR}", "layer": "env", "host": resolved_host, "reason": "env_disabled"}
        prefix += "invalid_env_fallback:"

    proj_state, proj_val = _read_project_task_dispatch(cwd=cwd, project_config=project_config)
    if proj_state == "valid" and proj_val is not None:
        base_reason = "project_enabled" if proj_val else "project_disabled"
        return {"enabled": proj_val, "source": "project:.sulde-config.yaml", "layer": "project", "host": resolved_host, "reason": f"{prefix}{base_reason}"}
    if proj_state == "invalid":
        prefix += "invalid_project_fallback:"

    if resolved_host in VALID_HOSTS:
        payload, hf_status = read_host_features(sulde_home=sulde_home, env=active_env)
        if hf_status == "corrupt":
            return {"enabled": True, "source": "default", "layer": "default", "host": resolved_host, "reason": f"{prefix}corrupt_host_features_fallback"}
        if hf_status == "ok":
            entry = payload["hosts"].get(resolved_host)
            if isinstance(entry, dict) and type(entry.get("task_dispatch")) is bool:
                val = entry["task_dispatch"]
                base_reason = "host_enabled" if val else "host_disabled"
                return {"enabled": val, "source": f"host:{HOST_FEATURES_FILENAME}", "layer": "host", "host": resolved_host, "reason": f"{prefix}{base_reason}"}

    return {"enabled": True, "source": "default", "layer": "default", "host": resolved_host, "reason": f"{prefix}default_enabled"}


def re_enable_hint(decision: Mapping[str, Any]) -> str:
    layer = str(decision.get("layer") or "")
    host = str(decision.get("host") or "")
    if layer == "env":
        return f"unset {ENV_VAR} (or set {ENV_VAR}=1)"
    if layer == "project":
        return f"set features.task_dispatch: true in .sulde-config.yaml (or override with {ENV_VAR}=1)"
    if layer == "host":
        target = host if host in VALID_HOSTS else "all"
        return f"run configure-global.py --target {target} --task-dispatch on (or override with {ENV_VAR}=1)"
    return f"set {ENV_VAR}=1"


def disabled_payload(decision: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "status": "disabled",
        "error": "task_dispatch_disabled",
        "reason": "task_dispatch_disabled",
        "task_dispatch": dict(decision),
        "re_enable": re_enable_hint(decision),
    }


def is_dispatch_skill(name: str) -> bool:
    leaf = str(name or "").strip().replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    return leaf in TASK_DISPATCH_SKILLS


def resolve_staging_dispatch(
    target: str,
    mode: str = "auto",
    sulde_home: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    norm = str(mode or "auto").strip().lower()
    if norm == "on":
        return True
    if norm == "off":
        return False
    if norm == "auto":
        return resolve_host_dispatch_enabled(target, sulde_home=sulde_home, env=env)
    raise ValueError(f"invalid task_dispatch mode: {mode!r}")


def map_skill_dirs(paths: Iterable[Path]) -> dict[str, Path]:
    """Map unique skill leaf name -> repo-relative skill parent dir."""
    skill_dirs: dict[str, Path] = {}
    for rel in paths:
        if rel.parts and rel.parts[0] == "skills" and rel.name == "SKILL.md":
            parent = rel.parent
            leaf = parent.name
            if leaf in skill_dirs and skill_dirs[leaf] != parent:
                raise ValueError(f"duplicate skill leaf {leaf!r}: {skill_dirs[leaf]} vs {parent}")
            skill_dirs[leaf] = parent
    return skill_dirs


def staged_skill_dest(
    rel_path: Path,
    skill_dirs: Mapping[str, Path],
    *,
    enabled: bool,
    flatten: bool = False,
) -> Path | None:
    """Compute staged destination under skills/ or disabled-skills/ for a tracked skill file."""
    for leaf, parent in skill_dirs.items():
        if not rel_path.is_relative_to(parent):
            continue
        inside = rel_path.relative_to(parent)
        if enabled or not is_dispatch_skill(leaf):
            return Path("skills") / leaf / inside if flatten else rel_path
        parked_inside = Path("SKILL.md.disabled") if inside == Path("SKILL.md") else inside
        if flatten:
            return Path("disabled-skills") / leaf / parked_inside
        return Path("disabled-skills") / parent.relative_to("skills") / parked_inside
    return None


_MAX_TREE_DEPTH = 32
_MAX_TREE_ENTRIES = 100_000


def _bounded_tree_entries(root: Path, *, max_depth: int = _MAX_TREE_DEPTH) -> list[Path]:
    collected: list[Path] = []
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack:
        current, depth = stack.pop()
        if depth > max_depth:
            raise ValueError(f"plugin tree exceeds max depth {max_depth}: {current}")
        for entry in current.iterdir():
            if entry.name == ".git":
                raise ValueError(f"plugin tree contains repository metadata: {root}")
            if _is_reparse_or_symlink(entry):
                raise ValueError(f"plugin tree contains a symlink or reparse point: {entry}")
            collected.append(entry)
            if len(collected) > _MAX_TREE_ENTRIES:
                raise ValueError(f"plugin tree exceeds max entries {_MAX_TREE_ENTRIES}: {root}")
            try:
                meta = entry.lstat()
            except OSError as exc:
                raise ValueError(f"plugin tree entry is unreadable: {entry}") from exc
            if stat.S_ISDIR(meta.st_mode) and not _is_reparse_or_symlink(entry):
                stack.append((entry, depth + 1))
    return collected


def plugin_tree_digest(root: Path) -> str:
    """Hash every regular file matching install_codex_plugin.tree_digest via bounded iterdir."""
    if _is_reparse_or_symlink(root) or not root.is_dir():
        raise ValueError(f"plugin tree is missing or linked: {root}")
    collected = _bounded_tree_entries(root)
    digest = hashlib.sha256()
    for path in sorted(collected):
        try:
            meta = path.lstat()
        except OSError as exc:
            raise ValueError(f"plugin tree entry is unreadable: {path}") from exc
        if stat.S_ISLNK(meta.st_mode) or _is_reparse_or_symlink(path):
            raise ValueError(f"plugin tree contains a symlink or reparse point: {path}")
        rel_parts = path.relative_to(root).parts
        if "__pycache__" in rel_parts or path.suffix.casefold() == ".pyc":
            raise ValueError(f"plugin tree contains executable Python bytecode: {path}")
        if stat.S_ISDIR(meta.st_mode):
            continue
        if not stat.S_ISREG(meta.st_mode):
            raise ValueError(f"plugin tree contains a non-regular entry: {path}")
        if meta.st_nlink != 1:
            raise ValueError(f"plugin tree contains an ambiguous hard link: {path}")
        relative = path.relative_to(root).as_posix().encode("utf-8")
        digest.update(len(relative).to_bytes(8, "big"))
        digest.update(relative)
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    return digest.hexdigest()


def _scan_skill_dirs(base: Path, marker_filename: str) -> list[Path]:
    if not os.path.lexists(base):
        return []
    if _is_reparse_or_symlink(base) or not base.is_dir():
        raise OSError(f"unsafe or non-directory skill root: {base}")
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        current = Path(dirpath)
        for dname in list(dirnames):
            if _is_reparse_or_symlink(current / dname):
                raise OSError(f"refusing symlink skill directory: {current / dname}")
        if marker_filename in filenames:
            found.append(current.relative_to(base))
            dirnames.clear()
    return sorted(found)


def _prune_empty_dirs(root: Path, *, remove_root: bool, max_depth: int = 8) -> None:
    if not os.path.lexists(root) or _is_reparse_or_symlink(root) or not root.is_dir():
        return
    dirs: list[Path] = []
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack:
        cur, depth = stack.pop()
        dirs.append(cur)
        if depth >= max_depth:
            continue
        for child in cur.iterdir():
            if not _is_reparse_or_symlink(child) and child.is_dir():
                stack.append((child, depth + 1))
    for cur in reversed(dirs):
        if cur == root and not remove_root:
            continue
        try:
            if not any(cur.iterdir()):
                cur.rmdir()
        except OSError:
            pass


def inspect_plugin_dispatch_skills(plugin_root: Path) -> dict[str, list[str]]:
    """Read-only inspection of active vs parked dispatch skills under plugin_root."""
    skills_dir = plugin_root / "skills"
    disabled_dir = plugin_root / "disabled-skills"
    active = [rel.name for rel in _scan_skill_dirs(skills_dir, "SKILL.md") if is_dispatch_skill(rel.name)]
    parked = [rel.name for rel in _scan_skill_dirs(disabled_dir, "SKILL.md.disabled") if is_dispatch_skill(rel.name)]
    return {"active_dispatch_skills": sorted(active), "parked_dispatch_skills": sorted(parked)}


def _safe_move_skill_dir(plugin_root: Path, src: Path, dst: Path) -> None:
    if (
        _is_reparse_or_symlink(dst)
        or _is_reparse_or_symlink(dst.parent)
        or _has_symlink_ancestor(dst.parent, stop_at=plugin_root)
        or _has_symlink_ancestor(dst, stop_at=plugin_root)
    ):
        raise OSError(f"refusing symlink or reparse skill target: {dst}")
    if os.path.lexists(dst):
        shutil.rmtree(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    if _is_reparse_or_symlink(dst.parent) or _has_symlink_ancestor(dst.parent, stop_at=plugin_root):
        raise OSError(f"refusing symlink or reparse skill parent: {dst.parent}")
    shutil.move(str(src), str(dst))


def sync_plugin_dispatch_skills(
    plugin_root: Path,
    *,
    enabled: bool,
    source_root: Path | None = None,
) -> dict[str, Any]:
    """Losslessly park (off) or restore (on) TASK_DISPATCH_SKILLS under plugin_root."""
    del source_root
    if _is_reparse_or_symlink(plugin_root) or not plugin_root.is_dir():
        raise OSError(f"invalid plugin root: {plugin_root}")
    skills_dir = plugin_root / "skills"
    disabled_dir = plugin_root / "disabled-skills"
    moved: list[str] = []

    if not enabled:
        for rel in _scan_skill_dirs(skills_dir, "SKILL.md"):
            if not is_dispatch_skill(rel.name):
                continue
            dst = disabled_dir / rel
            _safe_move_skill_dir(plugin_root, skills_dir / rel, dst)
            skill_md = dst / "SKILL.md"
            if skill_md.is_file():
                os.replace(skill_md, dst / "SKILL.md.disabled")
            moved.append(rel.as_posix())
        for rel in _scan_skill_dirs(disabled_dir, "SKILL.md"):
            skill_md = disabled_dir / rel / "SKILL.md"
            if skill_md.is_file():
                os.replace(skill_md, disabled_dir / rel / "SKILL.md.disabled")
        _prune_empty_dirs(skills_dir, remove_root=False)
    else:
        for rel in _scan_skill_dirs(disabled_dir, "SKILL.md.disabled"):
            if not is_dispatch_skill(rel.name):
                continue
            dst = skills_dir / rel
            _safe_move_skill_dir(plugin_root, disabled_dir / rel, dst)
            parked_md = dst / "SKILL.md.disabled"
            if parked_md.is_file():
                os.replace(parked_md, dst / "SKILL.md")
            moved.append(rel.as_posix())
        _prune_empty_dirs(disabled_dir, remove_root=True)

    counts = inspect_plugin_dispatch_skills(plugin_root)
    return {
        "enabled": enabled,
        "changed": bool(moved),
        "moved": sorted(moved),
        **counts,
    }


def status_projection(
    *,
    sulde_home: Path | str | None = None,
    cwd: Path | str | None = None,
    host: str | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Compact read-only projection for sulde-status.py (~210B JSON)."""
    _payload, hf_status = read_host_features(sulde_home=sulde_home, env=env)
    hosts = {
        h: resolve_host_dispatch_enabled(h, sulde_home=sulde_home, env=env)
        for h in sorted(VALID_HOSTS)
    }
    effective = resolve_task_dispatch(
        host=host, cwd=cwd, sulde_home=sulde_home, env=env
    )
    return {
        "effective": effective,
        "host_features_status": hf_status,
        "hosts": hosts,
    }
