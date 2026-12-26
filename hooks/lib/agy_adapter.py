"""Native Antigravity (AGY) Hook adapter, immutable event queue, and deferred delivery."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import random
import re
import sys
import tempfile
import time
from typing import Any
import uuid

_HOOKS_LIB = Path(__file__).resolve().parent
_REPO_ROOT = _HOOKS_LIB.parents[1]

try:
    from sulde.advisory.context_packer import P0, P1, P2, ContextSegment, pack_segments
except ModuleNotFoundError:
    _boot_spec = importlib.util.spec_from_file_location(
        "_sulde_agy_adapter_bootstrap", _REPO_ROOT / "scripts" / "kb" / "sulde_paths.py"
    )
    if _boot_spec is None or _boot_spec.loader is None:
        raise
    _boot_mod = importlib.util.module_from_spec(_boot_spec)
    sys.modules[_boot_spec.name] = _boot_mod
    _boot_spec.loader.exec_module(_boot_mod)
    from sulde.advisory.context_packer import P0, P1, P2, ContextSegment, pack_segments
from sulde.advisory.guardian import evaluate as guardian_evaluate, observe as guardian_observe
from sulde.loader import load_module as _load_module
from sulde.paths import kb_home
from sulde.platform.file_lock import lock_exclusive_nonblocking, unlock
from sulde.platform.path_guard import (
    has_symlink_ancestor,
    is_reparse_or_symlink,
    open_regular_lock,
    read_bounded_regular_bytes,
)

agy_dedup = _load_module(_HOOKS_LIB / "agy_dedup.py", name="agy_dedup")
prompt_noise = _load_module(_HOOKS_LIB / "prompt_noise.py", name="prompt_noise")
kb_feedback = _load_module(_HOOKS_LIB / "kb_feedback.py", name="kb_feedback")
kb_recall = _load_module(_HOOKS_LIB / "kb_recall.py", name="kb_recall")
mem_capture = _load_module(_HOOKS_LIB / "mem_capture.py", name="mem_capture")
mem_recall = _load_module(_HOOKS_LIB / "mem_recall.py", name="mem_recall")
task_issue_delivery = _load_module(_REPO_ROOT / "scripts" / "kb" / "task_issue_delivery.py", name="task_issue_delivery")
_agy_transcript = _load_module(_REPO_ROOT / "tools" / "kb-index" / "agy_transcript.py", name="agy_transcript")
_DEFAULT_GUARDIAN_EVALUATE = guardian_evaluate
_DEFAULT_MEM_RECALL_COLLECT = mem_recall.collect

MAX_QUEUE_FILES = 16
MAX_QUEUE_BYTES = 32 * 1024
QUEUE_TTL_SECONDS = 15 * 60
MAX_DELIVERY_CHARS = 4096
MAX_PRE_INVOCATION_CHARS = 1480
ORDINARY_PRE_INVOCATION_CHARS = 900
META_MAX_ENTRIES = 512
LOCK_RETRY_DEADLINE_SECONDS = 0.2

_EXIT_CODE_RE = re.compile(r"\b(?:exit\s+status|exit\s+code|code)\s+(-?\d+)\b", re.IGNORECASE)
_SAFE_CONV_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_READ_TOOLS = {"read_file", "view_file", "view_file_outline", "view_code_item", "read"}
_EDIT_TOOLS = {"edit_file", "replace_file_content", "multi_replace_file_content"}
_WRITE_TOOLS = {"write_file", "write_to_file"}
_EXEC_TOOLS = {"run_command"}
_VALID_SESSION_TYPES = frozenset({"top_level", "invoke_subagent", "swarm_worker", "codex", "claude", "unknown"})


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if is_reparse_or_symlink(path) or is_reparse_or_symlink(path.parent):
        return
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _resolve_cwd(raw: dict[str, Any]) -> str:
    candidate = raw.get("cwd") or raw.get("working_directory") or raw.get("workspacePath")
    if isinstance(candidate, str) and candidate.strip():
        return candidate.strip()
    workspaces = raw.get("workspacePaths")
    if isinstance(workspaces, list):
        for item in workspaces:
            if isinstance(item, str) and item.strip():
                return item.strip()
    return os.getcwd()


def _parse_exit_code(error_val: Any) -> int | None:
    if isinstance(error_val, int) and not isinstance(error_val, bool) and error_val != 0:
        return error_val
    if isinstance(error_val, str) and error_val.strip():
        match = _EXIT_CODE_RE.search(error_val)
        if match:
            try:
                code = int(match.group(1))
                return code if code != 0 else 1
            except ValueError:
                return 1
        return 1
    if error_val:
        return 1
    return None


def _normalize_tool(tool_call: dict[str, Any]) -> tuple[str, dict[str, Any], str]:
    raw_name = str(tool_call.get("name") or "").strip()
    lower = raw_name.lower()
    raw_args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
    tool_input = dict(raw_args)

    if lower in _EXEC_TOOLS:
        canonical = "Bash"
        if isinstance(cmd := raw_args.get("CommandLine") or raw_args.get("command"), str):
            tool_input["command"] = cmd
    elif lower in _EDIT_TOOLS or lower in _WRITE_TOOLS:
        canonical = "Edit" if lower in _EDIT_TOOLS else "Write"
        if isinstance(fpath := raw_args.get("Path") or raw_args.get("TargetFile") or raw_args.get("file_path"), str):
            tool_input["file_path"] = fpath
    elif lower in _READ_TOOLS:
        canonical = "Read"
        fpath = raw_args.get("Path") or raw_args.get("AbsolutePath") or raw_args.get("TargetFile") or raw_args.get("file_path")
        if isinstance(fpath, str):
            tool_input["file_path"] = fpath
    else:
        canonical = raw_name or "unknown"

    call_id = str(tool_call.get("id") or "")
    return canonical, tool_input, call_id


def _probe_agy_brain_transcript(conv_id: str) -> Path | None:
    if not _SAFE_CONV_ID_RE.fullmatch(conv_id):
        return None
    try:
        home = Path.home()
    except (OSError, RuntimeError):
        return None
    candidate = (
        home / ".gemini" / "antigravity-cli" / "brain" / conv_id
        / ".system_generated" / "logs" / "transcript.jsonl"
    )
    try:
        if is_reparse_or_symlink(candidate) or has_symlink_ancestor(candidate, stop_at=home):
            return None
        if candidate.is_file():
            return candidate
    except OSError:
        return None
    return None


def _apply_pre_invocation_anchor(
    normalized: dict[str, Any], conv_id: str, prompt_str: str, *, allow_msg_fallback: bool = True
) -> None:
    transcript_path = str(normalized.get("transcript_path") or "").strip()
    if not transcript_path and _SAFE_CONV_ID_RE.fullmatch(conv_id):
        probed = _probe_agy_brain_transcript(conv_id)
        if probed is not None:
            transcript_path = str(probed)
            normalized["transcript_path"] = transcript_path
    anchor = (
        _agy_transcript.extract_latest_turn_anchor(Path(transcript_path).expanduser())
        if transcript_path
        else None
    )
    latest_user = anchor.get("latest_user_input") if isinstance(anchor, dict) else None
    latest_msg = anchor.get("latest_message") if isinstance(anchor, dict) else None
    has_swarm = bool(isinstance(anchor, dict) and anchor.get("has_swarm_marker"))
    if prompt_str.strip():
        if not normalized.get("prompt_source"):
            normalized["prompt_source"] = "last_user_input"
        if isinstance(latest_user, dict) and latest_user.get("step_index") is not None:
            normalized["turn_anchor_step"] = latest_user["step_index"]
    elif allow_msg_fallback:
        msg_superseded = (
            isinstance(latest_user, dict)
            and isinstance(latest_msg, dict)
            and int(latest_user["step_index"]) > int(latest_msg["step_index"])
        )
        if isinstance(latest_msg, dict) and latest_msg.get("text") and not msg_superseded:
            normalized["prompt"] = prompt_noise.strip_host_envelope(str(latest_msg["text"]))
            normalized["prompt_source"] = "transcript_message"
            normalized["turn_anchor_step"] = latest_msg["step_index"]
    if not normalized.get("session_type"):
        if has_swarm and not latest_user:
            normalized["session_type"] = "swarm_worker"
        elif normalized.get("prompt_source") in {"transcript_message", "message_fallback"} or (
            "[Message]" in prompt_str and "sender=" in prompt_str
        ):
            normalized["session_type"] = "invoke_subagent"
        else:
            normalized["session_type"] = "top_level"


def normalize_agy_payload(event: str, raw: dict[str, Any]) -> dict[str, Any]:
    """Translate camelCase AGY protojson stdin into Sulde's canonical hook payload."""
    conv_id = str(
        raw.get("conversationId")
        or raw.get("conversation_id")
        or raw.get("session_id")
        or os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
        or ""
    ).strip()
    cwd = _resolve_cwd(raw)
    transcript_path = str(raw.get("transcriptPath") or raw.get("transcript_path") or "").strip()
    prompt_text = raw.get("lastUserInput")
    if prompt_text is None:
        prompt_text = raw.get("prompt")
    prompt_str = str(prompt_text or "")
    if "<USER_REQUEST>" in prompt_str:
        prompt_str = _agy_transcript.strip_agy_user_wrappers(prompt_str)
    raw_prompt_had_text = bool(prompt_str.strip())
    prompt_str = prompt_noise.strip_host_envelope(prompt_str)

    normalized: dict[str, Any] = {
        "client": "agy",
        "provider": "agy",
        "hook_event_name": event,
        "session_id": conv_id,
        "conversation_id": conv_id,
        "cwd": cwd,
        "transcript_path": transcript_path,
        "prompt": prompt_str,
        "sulde_observation_source": os.environ.get(
            "SULDE_HOOK_OBSERVATION_SOURCE", "live_host_hook"
        ),
    }
    for src_k, dst_k in (
        ("initialNumSteps", "turn_initial_steps"),
        ("invocationNum", "invocation_num"),
        ("stepIdx", "step_idx"),
        ("executionNum", "execution_num"),
        ("terminationReason", "termination_reason"),
    ):
        if src_k in raw:
            normalized[dst_k] = raw.get(src_k)
    if "continuationActive" in raw:
        normalized["continuation_active"] = bool(raw.get("continuationActive"))
    for key in ("task_id", "task_version"):
        if isinstance(raw.get(key), str) and raw.get(key):
            normalized[key] = raw[key]
    raw_st = str(raw.get("session_type") or raw.get("sessionType") or "").strip().lower()
    if raw_st in _VALID_SESSION_TYPES:
        normalized["session_type"] = raw_st
    if raw.get("prompt_source") == "message_fallback":
        normalized["prompt_source"] = "message_fallback"

    tool_call = raw.get("toolCall")
    if isinstance(tool_call, dict):
        tool_name, tool_input, call_id = _normalize_tool(tool_call)
        normalized["tool_name"] = tool_name
        normalized["tool_input"] = tool_input
        normalized["raw_tool_name"] = str(tool_call.get("name") or "")
        if call_id:
            normalized["call_id"] = call_id
            normalized["tool_use_id"] = call_id

    error_val = raw.get("error")
    if error_val is not None and error_val != "":
        exit_code = _parse_exit_code(error_val)
        normalized["error"] = error_val
        normalized["tool_response"] = {
            "exit_code": exit_code if exit_code is not None else 1,
            "is_error": True,
            "error": str(error_val),
        }
    elif isinstance(raw.get("tool_response"), dict):
        normalized["tool_response"] = dict(raw["tool_response"])
    if event == "PreInvocation":
        _apply_pre_invocation_anchor(normalized, conv_id, prompt_str, allow_msg_fallback=not raw_prompt_had_text)
    elif event == "Stop" and not transcript_path:
        raw_conv = conv_id[4:] if conv_id.startswith("agy:") else conv_id
        if _SAFE_CONV_ID_RE.fullmatch(raw_conv) and (probed := _probe_agy_brain_transcript(raw_conv)) is not None:
            normalized["transcript_path"] = str(probed)
    return normalized


def update_session_meta(
    conv_id: str,
    cwd: str,
    *,
    session_type: str = "",
    preserve_specialized: bool = False,
    home: Path | None = None,
) -> str:
    """Persist bounded LRU conversation_id -> {cwd, project, session_type, updated_at}."""
    st = session_type.strip().lower() if isinstance(session_type, str) else ""
    st = st if st in _VALID_SESSION_TYPES else ""
    if not conv_id:
        return st or "top_level"
    root = Path(home or kb_home()).expanduser().resolve()
    runtime_dir = root / "runtime"
    meta_path = runtime_dir / "agy-session-meta.json"
    if has_symlink_ancestor(meta_path, stop_at=root):
        return st or "top_level"
    try:
        runtime_dir.mkdir(parents=True, exist_ok=True)
        existing: dict[str, Any] = {}
        if meta_path.is_file() and not is_reparse_or_symlink(meta_path):
            loaded = json.loads(read_bounded_regular_bytes(meta_path, limit=512 * 1024).decode("utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        prev = existing.get(conv_id) if isinstance(existing.get(conv_id), dict) else {}
        prev_st = str(prev.get("session_type") or "").strip().lower()
        prev_st = prev_st if prev_st in _VALID_SESSION_TYPES else ""
        if preserve_specialized and prev_st in {"swarm_worker", "invoke_subagent"}:
            resolved_st = prev_st
        else:
            resolved_st = st or prev_st or "top_level"
        project = mem_capture.project_name(Path(cwd)) if cwd else "unknown"
        existing[conv_id] = {
            "cwd": cwd,
            "project": project,
            "session_type": resolved_st,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        if len(existing) > META_MAX_ENTRIES:
            ordered = sorted(existing.items(), key=lambda item: str((item[1] or {}).get("updated_at") or ""))
            existing = dict(ordered[-META_MAX_ENTRIES:])
        _atomic_write_json(meta_path, existing)
        return resolved_st
    except (OSError, ValueError, TypeError):
        return st or "top_level"


def _queue_dir(conv_id: str, home: Path) -> Path:
    conv_sha = hashlib.sha256((conv_id or "anonymous").encode("utf-8")).hexdigest()[:24]
    return home / "runtime" / "agy-pending" / conv_sha


@contextmanager
def _conversation_queue_lock(qdir: Path, home: Path):
    qdir.mkdir(parents=True, exist_ok=True)
    lock_path = qdir / ".queue.lock"
    if has_symlink_ancestor(lock_path, stop_at=home):
        raise OSError("unsafe_queue_lock_path")
    deadline = time.monotonic() + LOCK_RETRY_DEADLINE_SECONDS
    with open_regular_lock(lock_path, stop_at=home) as handle:
        while True:
            try:
                lock_exclusive_nonblocking(handle)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(random.uniform(0.005, 0.02))
        try:
            yield
        finally:
            unlock(handle)


def _delivery_keys(token: dict[str, Any] | None) -> list[tuple[str, str, str]]:
    if not isinstance(token, dict):
        return []
    boundary = str((token.get("notification") or {}).get("boundary_key") or "")
    keys: list[tuple[str, str, str]] = []
    for item in token.get("items") or []:
        if isinstance(item, dict) and item.get("issue_id") and item.get("occurrence_id"):
            keys.append((str(item["issue_id"]), str(item["occurrence_id"]), boundary))
    return keys


def _discard_record(record: dict[str, Any], settled_keys: set[tuple[str, str, str]]) -> None:
    raw_token = record.get("delivery")
    token = task_issue_delivery.deserialize_delivery_token(raw_token) if raw_token else None
    if not token or not token.get("items"):
        return
    boundary = str((token.get("notification") or {}).get("boundary_key") or "")
    fresh_items = []
    for item in token["items"]:
        key = (str(item.get("issue_id") or ""), str(item.get("occurrence_id") or ""), boundary)
        if key not in settled_keys:
            settled_keys.add(key)
            fresh_items.append(item)
    if fresh_items:
        token["items"] = fresh_items
        task_issue_delivery.finish(token, send_failed="queue_discarded")


def _load_queue_records(qdir: Path) -> list[tuple[Path, dict[str, Any], int]]:
    rows: list[tuple[Path, dict[str, Any], int]] = []
    if not qdir.is_dir():
        return rows
    for path in sorted(qdir.glob("*.json")):
        if is_reparse_or_symlink(path) or not path.is_file():
            continue
        try:
            raw = read_bounded_regular_bytes(path, limit=MAX_QUEUE_BYTES)
            obj = json.loads(raw.decode("utf-8"))
            if isinstance(obj, dict):
                rows.append((path, obj, len(raw)))
            else:
                path.unlink(missing_ok=True)
        except (OSError, ValueError):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
    return rows


def enqueue_pending(
    conv_id: str,
    *,
    context: str,
    delivery: dict[str, Any] | None,
    turn_initial_steps: Any = None,
    invocation_num: Any = None,
    call_id: str = "",
    home: Path | None = None,
) -> Path | None:
    """Atomically enqueue one immutable advisory event under per-conversation OS lock."""
    if not context and not (delivery and delivery.get("items")):
        return None
    root = Path(home or kb_home()).expanduser().resolve()
    qdir = _queue_dir(conv_id, root)
    serialized_delivery = task_issue_delivery.serialize_delivery_token(delivery)
    record = {
        "schema": "sulde-agy-pending-v1",
        "created_at": time.time(),
        "turn_initial_steps": turn_initial_steps,
        "invocation_num": invocation_num,
        "context": context,
        "delivery": serialized_delivery,
    }
    call_slug = re.sub(r"[^A-Za-z0-9]", "", call_id)[:8] or uuid.uuid4().hex[:8]
    entry_name = f"{time.time_ns()}-{os.getpid()}-{call_slug}.json"
    entry_path = qdir / entry_name
    now = time.time()
    settled: set[tuple[str, str, str]] = set()
    try:
        with _conversation_queue_lock(qdir, root):
            _atomic_write_json(entry_path, record)
            records = _load_queue_records(qdir)
            # Evict expired first, then FIFO if over file count or total byte budget.
            kept: list[tuple[Path, dict[str, Any], int]] = []
            for path, obj, size in records:
                age = now - float(obj.get("created_at") or 0)
                if age > QUEUE_TTL_SECONDS:
                    path.unlink(missing_ok=True)
                    _discard_record(obj, settled)
                else:
                    kept.append((path, obj, size))
            total_bytes = sum(size for _, _, size in kept)
            while len(kept) > MAX_QUEUE_FILES or (len(kept) > 1 and total_bytes > MAX_QUEUE_BYTES):
                old_path, old_obj, old_size = kept.pop(0)
                total_bytes -= old_size
                old_path.unlink(missing_ok=True)
                _discard_record(old_obj, settled)
            return entry_path if entry_path.exists() else None
    except (OSError, BlockingIOError):
        return None


def purge_stale_queue(
    conv_id: str,
    *,
    current_turn_initial_steps: Any = None,
    purge_all: bool = False,
    home: Path | None = None,
) -> int:
    """Clean expired or prior-turn queue files under the shared per-conversation OS lock."""
    root = Path(home or kb_home()).expanduser().resolve()
    qdir = _queue_dir(conv_id, root)
    if not qdir.is_dir():
        return 0
    now = time.time()
    removed = 0
    settled: set[tuple[str, str, str]] = set()
    try:
        with _conversation_queue_lock(qdir, root):
            for path, obj, _size in _load_queue_records(qdir):
                age = now - float(obj.get("created_at") or 0)
                turn_mismatch = (
                    current_turn_initial_steps is not None
                    and obj.get("turn_initial_steps") is not None
                    and obj.get("turn_initial_steps") != current_turn_initial_steps
                )
                if purge_all or age > QUEUE_TTL_SECONDS or turn_mismatch:
                    path.unlink(missing_ok=True)
                    _discard_record(obj, settled)
                    removed += 1
    except (OSError, BlockingIOError):
        return removed
    return removed


def drain_pending_for_post_invocation(
    conv_id: str,
    *,
    turn_initial_steps: Any = None,
    home: Path | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Drain current-turn queue under shared OS lock, dedup tokens, and pack <= 4096 chars."""
    root = Path(home or kb_home()).expanduser().resolve()
    qdir = _queue_dir(conv_id, root)
    if not qdir.is_dir():
        return "", []
    now = time.time()
    settled: set[tuple[str, str, str]] = set()
    active_records: list[dict[str, Any]] = []
    try:
        with _conversation_queue_lock(qdir, root):
            for path, obj, _size in _load_queue_records(qdir):
                path.unlink(missing_ok=True)
                age = now - float(obj.get("created_at") or 0)
                turn_mismatch = (
                    turn_initial_steps is not None
                    and obj.get("turn_initial_steps") is not None
                    and obj.get("turn_initial_steps") != turn_initial_steps
                )
                if age > QUEUE_TTL_SECONDS or turn_mismatch:
                    _discard_record(obj, settled)
                else:
                    active_records.append(obj)
    except (OSError, BlockingIOError):
        return "", []

    segments: list[ContextSegment] = []
    seen_texts: set[str] = set()
    deduped_tokens: list[dict[str, Any]] = []
    seen_delivery_keys: set[tuple[str, str, str]] = set(settled)

    for obj in active_records:
        text = str(obj.get("context") or "").strip()
        if text and text not in seen_texts:
            seen_texts.add(text)
            priority = P1 if "[Sulde 问题提示" in text or "[Sulde 风险提示" in text else P2
            segments.append(ContextSegment(text=text, priority=priority))
        raw_token = obj.get("delivery")
        token = task_issue_delivery.deserialize_delivery_token(raw_token) if raw_token else None
        if token and token.get("items"):
            boundary = str((token.get("notification") or {}).get("boundary_key") or "")
            unique_items = []
            for item in token["items"]:
                key = (str(item.get("issue_id") or ""), str(item.get("occurrence_id") or ""), boundary)
                if key not in seen_delivery_keys:
                    seen_delivery_keys.add(key)
                    unique_items.append(item)
            if unique_items:
                token["items"] = unique_items
                deduped_tokens.append(token)

    packed = pack_segments(segments, MAX_DELIVERY_CHARS) if segments else ""
    return packed, deduped_tokens


def _inject_steps_response(text: str, *, include_termination: bool = False) -> dict[str, Any]:
    if not text:
        return {"terminationBehavior": ""} if include_termination else {}
    response: dict[str, Any] = {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}
    if include_termination:
        response["terminationBehavior"] = ""
    return response


def _run_pre_invocation_recall(
    conv_id: str,
    payload: dict[str, Any],
    *,
    turn_key: str,
    home: Path,
    max_chars: int = agy_dedup.DEFAULT_PRE_INVOCATION_RECALL_MAX_CHARS,
) -> list[str]:
    prompt = prompt_noise.strip_host_envelope(payload.get("prompt"))
    if not prompt or prompt_noise.is_trivial_recall_prompt(prompt, min_chars=6) or prompt_noise.is_recall_noise(prompt):
        return []
    if not agy_dedup.claim_turn_recall(conv_id, home, turn_key):
        return []
    lines: list[str] = []
    try:
        lines.extend(kb_recall.collect(payload, home=home))
    except Exception as error:
        print(f"sulde: agy_kb_recall_unavailable ({type(error).__name__}); native_authority_unchanged", file=sys.stderr)
    kb_chars = sum(len(line) for line in lines) + max(0, len(lines) - 1)
    mem_budget = max(0, max_chars - kb_chars - (1 if lines else 0))
    try:
        if mem_recall.collect is _DEFAULT_MEM_RECALL_COLLECT:
            lines.extend(mem_recall.collect(payload, home=home, max_chars=mem_budget))
        else:
            lines.extend(mem_recall.collect(payload, home=home))
    except Exception as error:
        print(f"sulde: agy_mem_recall_unavailable ({type(error).__name__}); native_authority_unchanged", file=sys.stderr)
    fitted: list[str] = []
    used = 0
    for line in lines:
        if not isinstance(line, str) or not line:
            continue
        extra = len(line) + (1 if fitted else 0)
        if used + extra <= max_chars:
            fitted.append(line)
            used += extra
    if fitted:
        return fitted
    return agy_dedup.pack_pre_invocation_recall(lines, max_chars=max_chars)


def _run_stop_memory_capture(payload: dict[str, Any], *, home: Path) -> int:
    try:
        return int(mem_capture.run(payload, home=home, include_user_from_transcript=True))
    except Exception as error:
        print(f"sulde: agy_mem_capture_unavailable ({type(error).__name__}); native_authority_unchanged", file=sys.stderr)
        return 0


def _handle_session_start(conv_id: str, payload: dict[str, Any], *, root: Path) -> dict[str, Any]:
    purge_stale_queue(conv_id, purge_all=True, home=root)
    if guardian_evaluate is _DEFAULT_GUARDIAN_EVALUATE:
        evaluated = guardian_evaluate("SessionStart", payload, defer_delivery=True, home=root)
    else:
        evaluated = guardian_evaluate("SessionStart", payload, defer_delivery=True)
    segments = agy_dedup.extract_segments(evaluated)
    agy_dedup.record_session_start(
        conv_id, root, guidance=segments["guidance"], guidance_tier=segments["guidance_tier"]
    )
    context = pack_segments([ContextSegment(text=evaluated["context"], priority=P0)], MAX_DELIVERY_CHARS)
    response = _inject_steps_response(context, include_termination=False)
    token = evaluated.get("delivery")
    if context and token:
        task_issue_delivery.finish(token)
    return response


def _handle_pre_invocation(conv_id: str, payload: dict[str, Any], *, root: Path) -> dict[str, Any]:
    turn_steps = payload.get("turn_initial_steps")
    purge_stale_queue(conv_id, current_turn_initial_steps=turn_steps, home=root)
    if not payload.get("tool_name") and prompt_noise.is_short_approval_or_continuation(payload.get("prompt")):
        guardian_observe(payload, "PreInvocation", home=root)
        return _inject_steps_response("", include_termination=True)
    turn_key = agy_dedup.make_turn_key(payload)
    intent = agy_dedup.classify_prompt_intent(payload)
    snapshot = agy_dedup.load_state_snapshot(conv_id, root)
    same_turn = bool(snapshot.get("turn_key")) and snapshot.get("turn_key") == turn_key
    prior_targets = snapshot.get("turn_edit_targets") if isinstance(snapshot.get("turn_edit_targets"), list) else []
    is_new_edit_target = bool(intent.edit_target) and intent.edit_target not in prior_targets
    skip_diag = (not intent.allow_diagnosis) or (same_turn and bool(snapshot.get("turn_diag_fp")))
    skip_triage = (not intent.allow_triage) or (same_turn and bool(snapshot.get("turn_triage_fp")))
    skip_reuse = (not intent.allow_reuse) or (
        same_turn
        and (not is_new_edit_target)
        and (bool(snapshot.get("turn_reuse_fp")) or bool(snapshot.get("turn_reuse_checked")))
    )
    if guardian_evaluate is _DEFAULT_GUARDIAN_EVALUATE:
        evaluated = guardian_evaluate(
            "PreInvocation", payload, defer_delivery=True, home=root,
            skip_diagnostic=skip_diag, skip_triage=skip_triage, skip_reuse=skip_reuse, same_turn=same_turn,
        )
    else:
        evaluated = guardian_evaluate("PreInvocation", payload, defer_delivery=True)
    filtered = agy_dedup.filter_pre_invocation(
        conv_id, root, evaluated=evaluated, intent=intent, turn_key=turn_key, evaluated_reuse=not skip_reuse,
    )
    segs = agy_dedup.extract_segments(evaluated)
    filtered_texts = [text for _, text in filtered]
    expand_budget = bool(segs["issues"] or segs["risk"] or segs["guidance_reason"] in {"compacted", "periodic_refresh"})
    heavy_p1_count = sum(1 for k in ("diagnosis", "triage", "reuse") if segs.get(k) and segs[k] in filtered_texts)
    delivery_budget = (
        MAX_DELIVERY_CHARS if expand_budget
        else MAX_PRE_INVOCATION_CHARS if heavy_p1_count >= 2
        else ORDINARY_PRE_INVOCATION_CHARS
    )
    recall_budget = agy_dedup.compute_recall_budget(delivery_budget, filtered_texts)
    recall_lines = _run_pre_invocation_recall(conv_id, payload, turn_key=turn_key, home=root, max_chars=recall_budget)
    packed_segments = [ContextSegment(text=text, priority=prio) for prio, text in filtered]
    packed_segments.extend(ContextSegment(text=line, priority=P2) for line in recall_lines if line)
    context = pack_segments(packed_segments, delivery_budget) if packed_segments else ""
    response = _inject_steps_response(context, include_termination=True)
    token = evaluated.get("delivery")
    if context and token:
        task_issue_delivery.finish(token)
    return response


def handle_event(event: str, raw_payload: dict[str, Any], *, home: Path | None = None) -> dict[str, Any]:
    """Handle one AGY lifecycle hook event and return the native AGY JSON response."""
    root = Path(home or kb_home()).expanduser().resolve()
    payload = normalize_agy_payload(event, raw_payload)
    conv_id = str(payload.get("conversation_id") or "")
    explicit_st = str(raw_payload.get("session_type") or raw_payload.get("sessionType") or "").strip().lower() in _VALID_SESSION_TYPES
    detected_st = str(payload.get("session_type") or "")
    payload["session_type"] = update_session_meta(
        conv_id,
        str(payload.get("cwd") or ""),
        session_type=detected_st,
        preserve_specialized=(not explicit_st and detected_st == "top_level" and payload.get("prompt_source") != "last_user_input"),
        home=root,
    )

    if event == "SessionStart":
        return _handle_session_start(conv_id, payload, root=root)

    if event == "PreInvocation":
        return _handle_pre_invocation(conv_id, payload, root=root)

    if event == "PostToolUse":
        if guardian_evaluate is _DEFAULT_GUARDIAN_EVALUATE:
            evaluated = guardian_evaluate("PostToolUse", payload, defer_delivery=True, home=root)
        else:
            evaluated = guardian_evaluate("PostToolUse", payload, defer_delivery=True)
        raw_tool = str(payload.get("raw_tool_name") or payload.get("tool_name") or "").lower()
        if raw_tool in _READ_TOOLS:
            try:
                kb_feedback.run(payload)
            except (OSError, ValueError, TypeError, KeyError, RuntimeError) as err:
                print(f"sulde: kb_feedback_unavailable ({type(err).__name__})", file=sys.stderr)
        enqueue_pending(
            conv_id, context=evaluated["context"], delivery=evaluated.get("delivery"),
            turn_initial_steps=payload.get("turn_initial_steps"), invocation_num=payload.get("invocation_num"),
            call_id=str(payload.get("call_id") or ""), home=root,
        )
        return {}

    if event == "PostInvocation":
        guardian_observe(payload, "PostInvocation", home=root)
        text, tokens = drain_pending_for_post_invocation(conv_id, turn_initial_steps=payload.get("turn_initial_steps"), home=root)
        return {"_response": _inject_steps_response(text, include_termination=True), "_tokens": tokens}

    if event == "Stop":
        purge_stale_queue(conv_id, purge_all=True, home=root)
        _run_stop_memory_capture(payload, home=root)
        guardian_observe(payload, "Stop", home=root)
        return {"decision": ""}

    guardian_observe(payload, event, home=root)
    return {}


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    event = args[0] if args else "PostToolUse"
    try:
        raw_text = sys.stdin.read(2 * 1024 * 1024)
        raw = json.loads(raw_text) if raw_text.strip() else {}
        if not isinstance(raw, dict):
            raw = {}
    except (OSError, ValueError):
        raw = {}
    try:
        result = handle_event(event, raw)
        if "_response" in result and "_tokens" in result:
            response = result["_response"]
            tokens = result["_tokens"]
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            emitted = bool(response.get("injectSteps"))
            for token in tokens:
                task_issue_delivery.finish(
                    token, send_failed=None if emitted else "queue_discarded"
                )
        else:
            sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    except Exception as error:
        print(
            f"sulde: agy_adapter_unavailable ({type(error).__name__}); native_authority_unchanged",
            file=sys.stderr,
        )
        fallback = {"decision": ""} if event == "Stop" else {}
        sys.stdout.write(json.dumps(fallback, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
