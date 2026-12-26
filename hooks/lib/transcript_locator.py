"""Bounded multi-host transcript path locator and Codex rollout message parser."""

from __future__ import annotations

from datetime import datetime, timezone
import importlib.util, os, re
from pathlib import Path
from typing import Any, Callable, Mapping

_HERE = Path(__file__).resolve().parent


def _load_local(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load module: {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_MEMORY_SOURCE = _load_local("_sulde_locator_memory_source", _HERE / "memory_source.py")
try:
    from sulde.platform import path_guard as _PATH_GUARD
except ImportError:
    _PATH_GUARD = _load_local("_sulde_locator_path_guard", _HERE.parents[1] / "sulde" / "platform" / "path_guard.py")

_HOSTS = ("claude", "codex", "agy")
_SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,128}$")
_CODEX_MAX_DEPTH, _CODEX_MAX_ENTRIES, _CLAUDE_MAX_DIRS = 4, 512, 256
_CODEX_PRIVATE_CHANNELS = frozenset(_MEMORY_SOURCE.PRIVATE_CHANNELS) | frozenset({"thought", "commentary"})
_COMMON_NOISE_PREFIXES = ("<codex_internal_context", "<environment_context", "<permissions instructions", "<system-reminder", "<task-notification", "<turn_aborted")
_USER_INJECTED_PREFIXES = _COMMON_NOISE_PREFIXES + ("<apps_instructions", "<developer", "<plugins_instructions", "<recommended_plugins", "<skill", "<skills_instructions", "<system", "<user_shell_command", "# agents.md instructions", "# instructions")


def normalize_cwd_key(cwd: Any) -> str:
    """Normalize cwd across Windows drive-letter case, slash direction, and trailing slashes."""
    if not isinstance(cwd, (str, Path)) or not (raw := str(cwd).strip()):
        return ""
    norm = raw.replace("\\", "/")
    norm = ("//" + re.sub(r"/+", "/", norm[2:])) if norm.startswith("//") else re.sub(r"/+", "/", norm)
    if len(norm) >= 2 and norm[0].isascii() and norm[0].isalpha() and norm[1] == ":":
        norm = norm.lower()
        return (norm + "/") if len(norm) == 2 else (norm if len(norm) == 3 else norm.rstrip("/"))
    return norm if len(norm) <= 1 else norm.rstrip("/")


def _strip_host_prefix(session_id: str) -> str:
    raw = str(session_id or "").strip()
    lower = raw.lower()
    for prefix in (f"{h}{s}" for h in _HOSTS for s in (":", "_")):
        if lower.startswith(prefix) and len(raw) > len(prefix):
            return raw[len(prefix) :]
    return raw


def _host_base(env_key: str | None, default_sub: str = "") -> tuple[Path, Path] | None:
    if env_key and (env_val := os.environ.get(env_key, "").strip()):
        return (base := Path(env_val).expanduser()), base
    try:
        home = Path.home()
    except (OSError, RuntimeError):
        return None
    return (home / default_sub if default_sub else home), home


def _safe_existing_file(path: Path, *, stop_at: Path | None = None) -> Path | None:
    try:
        if _PATH_GUARD.is_reparse_or_symlink(path) or _PATH_GUARD.is_reparse_or_symlink(path.parent):
            return None
        if stop_at is not None and _PATH_GUARD.has_symlink_ancestor(path, stop_at=stop_at):
            return None
        return path if path.is_file() else None
    except (OSError, ValueError):
        return None


def _classify_entry(entry: os.DirEntry[str], matcher: Callable[[str], bool], allow_dir: bool) -> tuple[str, Path] | None:
    try:
        if entry.is_symlink() or _PATH_GUARD.is_reparse_or_symlink(entry_path := Path(entry.path)):
            return None
        if entry.is_file(follow_symlinks=False) and matcher(entry.name):
            return ("file", entry_path)
        return ("dir", entry_path) if allow_dir and entry.is_dir(follow_symlinks=False) else None
    except OSError:
        return None


def _bounded_scandir_find(root: Path, matcher: Callable[[str], bool], *, max_depth: int, max_entries: int, reverse: bool = True, stop_at: Path | None = None) -> Path | None:
    try:
        if not root.is_dir() or _PATH_GUARD.is_reparse_or_symlink(root) or (stop_at is not None and _PATH_GUARD.has_symlink_ancestor(root, stop_at=stop_at)):
            return None
    except (OSError, ValueError):
        return None
    stack, scanned = [(root, 0)], 0
    while stack and scanned < max_entries:
        cur_dir, depth = stack.pop()
        files, subdirs = [], []
        try:
            with os.scandir(cur_dir) as entries:
                for entry in entries:
                    if scanned >= max_entries:
                        break
                    scanned += 1
                    if (hit := _classify_entry(entry, matcher, depth + 1 < max_depth)) is not None:
                        (files if hit[0] == "file" else subdirs).append(hit[1])
        except OSError:
            continue
        if files:
            return sorted(files, key=lambda item: item.name, reverse=reverse)[0]
        stack.extend((sub, depth + 1) for sub in sorted(subdirs, key=lambda item: item.name, reverse=not reverse))
    return None


def _probe_agy(raw_id: str) -> Path | None:
    return None if (res := _host_base(None)) is None else _safe_existing_file(res[0] / ".gemini" / "antigravity-cli" / "brain" / raw_id / ".system_generated" / "logs" / "transcript.jsonl", stop_at=res[0])


def _probe_codex(raw_id: str) -> Path | None:
    return None if (res := _host_base("CODEX_HOME", ".codex")) is None else _bounded_scandir_find(res[0] / "sessions", lambda n: n.endswith(f"{raw_id}.jsonl"), max_depth=_CODEX_MAX_DEPTH, max_entries=_CODEX_MAX_ENTRIES, reverse=True, stop_at=res[1])


def _probe_claude(raw_id: str) -> Path | None:
    if (res := _host_base("CLAUDE_CONFIG_DIR", ".claude")) is None:
        return None
    projects_dir, stop_at, target = res[0] / "projects", res[1], f"{raw_id}.jsonl"
    try:
        if not projects_dir.is_dir() or _PATH_GUARD.is_reparse_or_symlink(projects_dir) or _PATH_GUARD.has_symlink_ancestor(projects_dir, stop_at=stop_at):
            return None
        if (direct := _safe_existing_file(projects_dir / target, stop_at=stop_at)) is not None:
            return direct
        with os.scandir(projects_dir) as entries:
            for idx, entry in enumerate(entries):
                if idx >= _CLAUDE_MAX_DIRS:
                    break
                if (hit := _classify_entry(entry, lambda _n: False, True)) is not None and (cand := _safe_existing_file(hit[1] / target, stop_at=stop_at)) is not None:
                    return cand
    except (OSError, ValueError):
        return None
    return None


def resolve_transcript_path(payload: Mapping[str, Any], session_id: str, source_host: str) -> Path | None:
    """Resolve an existing safe transcript file from payload or host-specific layout."""
    data = payload if isinstance(payload, Mapping) else {}
    if explicit := str(data.get("transcript_path") or data.get("transcriptPath") or "").strip():
        cand = Path(explicit).expanduser()
        try:
            if _PATH_GUARD.is_reparse_or_symlink(cand) or _PATH_GUARD.is_reparse_or_symlink(cand.parent):
                return None
            if cand.is_file():
                return cand
        except (OSError, ValueError):
            return None
    raw_session = session_id or str(data.get("session_id") or data.get("sessionId") or data.get("conversation_id") or data.get("conversationId") or "")
    if not (raw_id := _strip_host_prefix(raw_session)) or not _SAFE_SESSION_ID_RE.fullmatch(raw_id):
        return None
    host = str(source_host or "").strip().lower()
    probes = (_probe_agy,) if host == "agy" else (_probe_codex,) if host == "codex" else (_probe_claude,) if host == "claude" else (_probe_agy, _probe_codex, _probe_claude)
    return next((found for probe in probes if (found := probe(raw_id)) is not None), None)


def parse_codex_record(record: Any, *, include_user: bool = False) -> dict[str, Any] | None:
    """Extract visible Codex rollout response_item message text, hard-dropping private/tool noise."""
    if not isinstance(record, dict) or record.get("type") != "response_item":
        return None
    payload = record.get("payload")
    if not isinstance(payload, dict) or payload.get("type") != "message" or not _MEMORY_SOURCE.visible_message(record, payload):
        return None
    if any(str(obj.get(k) or "").strip().lower() in _CODEX_PRIVATE_CHANNELS for obj in (record, payload) for k in ("channel", "phase")):
        return None
    role = str(payload.get("role") or "").strip().lower()
    if role not in ({"assistant", "user"} if include_user else {"assistant"}) or not (text := _MEMORY_SOURCE.text_content(payload.get("content"))):
        return None
    if any(text.lstrip().lower().startswith(p) for p in (_USER_INJECTED_PREFIXES if role == "user" else _COMMON_NOISE_PREFIXES)):
        return None
    ts = str(record.get("timestamp") or payload.get("timestamp") or datetime.now(timezone.utc).isoformat())
    return {"role": role, "text": text, "timestamp": ts, "event_id": payload.get("id") or record.get("id")}
