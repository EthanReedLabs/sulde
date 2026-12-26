"""Strict whitelist parser for Antigravity (AGY) transcript.jsonl files."""

from __future__ import annotations

from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from typing import Any

try:
    from sulde.platform import path_guard as _PATH_GUARD
except ModuleNotFoundError:
    _pg_spec = importlib.util.spec_from_file_location(
        "_sulde_agy_transcript_path_guard",
        Path(__file__).resolve().parents[2] / "sulde" / "platform" / "path_guard.py",
    )
    if _pg_spec is None or _pg_spec.loader is None:
        raise
    _PATH_GUARD = importlib.util.module_from_spec(_pg_spec)
    _pg_spec.loader.exec_module(_PATH_GUARD)

_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_WRAPPER_BLOCK_RE = re.compile(
    r"<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE|EPHEMERAL_MESSAGE)>"
    r".*?</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE|EPHEMERAL_MESSAGE)>",
    re.DOTALL,
)
_SYSTEM_MSG_OPEN_RE = re.compile(r"(?:^|\r?\n)<SYSTEM_MESSAGE>[ \t]*\r?\n?")
_HOOK_INJECTED_RE = re.compile(
    r"The following system message was injected by a [^\n:]{1,64} hook:",
    re.IGNORECASE,
)
_MESSAGE_HEADER_RE = re.compile(
    r"^\[Message\]\s+(?P<meta>(?:[A-Za-z_][A-Za-z0-9_-]*=\S+\s+)*?)content=(?P<body>.*)$",
    re.DOTALL,
)
_SENDER_KV_RE = re.compile(r"(?:^|\s)sender=(\S+)")
_NON_TASK_SENDERS = frozenset({
    "system",
    "timer",
    "cron",
    "scheduler",
    "schedule",
    "background",
    "background_task",
    "task",
    "hook",
    "system_sdk",
})
_NON_TASK_BODY_RE = re.compile(
    r"^(?:"
    r"\[swarm\]\s+new\s+board\s+message\b"
    r"|Task\s+id\s+[\"']?[^\n]{1,120}\s+(?:finished|completed|failed|exited|still\s+running)\b"
    r"|Background\s+task\s+[^\n]{1,120}\s+(?:finished|completed|failed)\b"
    r"|Timer\s+(?:fired|expired|triggered)\b"
    r"|Cron\s+(?:triggered|fired)\b"
    r"|Scheduled\s+(?:task|timer|cron)\b"
    r")",
    re.IGNORECASE,
)
_SWARM_MARKER_BYTES_RE = re.compile(
    rb"(?:\[swarm\]|<swarm_worker>|swarm_wait|read_board|Swarm Worker|swarm message board)",
    re.IGNORECASE,
)
MAX_FULL_LINE_BYTES = 2 * 1024 * 1024
ANCHOR_HEAD_BYTES = 64 * 1024
ANCHOR_TAIL_BYTES = 512 * 1024
MAX_ANCHOR_TEXT_CHARS = 16384


def strip_agy_user_wrappers(text: str) -> str:
    """Extract clean user prompt text from AGY XML-wrapped USER_INPUT content."""
    if not isinstance(text, str):
        return ""
    match = _USER_REQUEST_RE.search(text)
    if match:
        return match.group(1).strip()
    cleaned = _WRAPPER_BLOCK_RE.sub("", text).strip()
    return cleaned


def _read_full_line(full_path: Path, line_number: int) -> dict[str, Any] | None:
    """Bounded read of a single 1-based line from sibling transcript_full.jsonl."""
    if line_number < 1 or not full_path.is_file() or full_path.is_symlink():
        return None
    try:
        with full_path.open("rb") as handle:
            for current, raw in enumerate(handle, start=1):
                if current == line_number:
                    if len(raw) > MAX_FULL_LINE_BYTES:
                        return None
                    obj = json.loads(raw.decode("utf-8", errors="replace"))
                    return obj if isinstance(obj, dict) else None
    except (OSError, ValueError):
        return None
    return None


def resolve_truncated_record(
    record: dict[str, Any],
    *,
    transcript_path: Path,
    line_number: int,
) -> dict[str, Any]:
    """Hydrate truncated_fields from sibling transcript_full.jsonl when present."""
    truncated = record.get("truncated_fields")
    if not isinstance(truncated, list) or not truncated:
        return record
    full_path = transcript_path.with_name("transcript_full.jsonl")
    full_record = _read_full_line(full_path, line_number)
    if not full_record:
        return record
    merged = dict(record)
    for field in truncated:
        if isinstance(field, str) and field in full_record:
            merged[field] = full_record[field]
    return merged


def is_agy_record(record: Any) -> bool:
    """Return True if a JSONL row uses Antigravity's step transcript schema."""
    if not isinstance(record, dict):
        return False
    return (
        "step_index" in record
        and isinstance(record.get("type"), str)
        and isinstance(record.get("source"), str)
    )


def parse_agy_record(
    record: Any,
    *,
    transcript_path: Path | None = None,
    line_number: int = 0,
    include_user: bool = True,
) -> dict[str, Any] | None:
    """Parse one AGY transcript row under strict whitelist filtering.

    Accepts ONLY:
      - ``type == "USER_INPUT"`` with ``source == "USER_EXPLICIT"`` (when ``include_user``)
      - ``type == "PLANNER_RESPONSE"`` with non-empty string ``content``
    Hard-drops ``GENERIC``, ``SYSTEM_MESSAGE``, ``ERROR_MESSAGE``, ``thinking``,
    and ``content=None``.
    """
    if not is_agy_record(record):
        return None
    rec_type = str(record.get("type") or "")
    source = str(record.get("source") or "")
    if rec_type == "USER_INPUT":
        if not include_user or source != "USER_EXPLICIT":
            return None
        role = "user"
    elif rec_type == "PLANNER_RESPONSE":
        role = "assistant"
    else:
        return None

    resolved = (
        resolve_truncated_record(record, transcript_path=transcript_path, line_number=line_number)
        if transcript_path is not None and line_number > 0
        else record
    )
    raw_content = resolved.get("content")
    if not isinstance(raw_content, str) or not raw_content.strip():
        return None
    text = strip_agy_user_wrappers(raw_content) if role == "user" else raw_content.strip()
    if not text:
        return None

    timestamp = str(
        resolved.get("created_at") or datetime.now(timezone.utc).isoformat()
    )
    step_index = resolved.get("step_index")
    event_id = f"agy-step:{step_index}" if step_index is not None else None
    return {
        "role": role,
        "text": text,
        "timestamp": timestamp,
        "event_id": event_id,
        "step_index": step_index,
    }


def _unwrap_system_message_block(content: str) -> str:
    """Strip AGY's outer preamble and <SYSTEM_MESSAGE> wrapper without losing inner prose."""
    open_match = _SYSTEM_MSG_OPEN_RE.search(content)
    block = content[open_match.end() :] if open_match else content
    close_idx = block.rfind("</SYSTEM_MESSAGE>")
    if close_idx != -1:
        block = block[:close_idx]
    return block.strip()


def _is_non_task_sender(sender: str) -> bool:
    lower = sender.strip().lower()
    if not lower or lower in _NON_TASK_SENDERS:
        return True
    if lower.startswith(("system/", "task-", "timer-", "cron-")):
        return True
    return "/task-" in lower or "/timer-" in lower or "/cron-" in lower


def extract_subagent_message(content: str) -> tuple[str, str] | None:
    """Extract (sender, text) from an AGY subagent/peer [Message] SYSTEM_MESSAGE.

    Strictly excludes hook-injected system messages, system/timer/background-task
    notifications, [Sulde ...] advisory text, and empty bodies. Caps text to
    MAX_ANCHOR_TEXT_CHARS.
    """
    if not isinstance(content, str) or not content.strip():
        return None
    block = _unwrap_system_message_block(content)
    if not block or _HOOK_INJECTED_RE.match(block):
        return None
    header_match = _MESSAGE_HEADER_RE.match(block)
    if header_match is None:
        return None
    sender_match = _SENDER_KV_RE.search(header_match.group("meta"))
    if sender_match is None:
        return None
    sender = sender_match.group(1).strip()
    if _is_non_task_sender(sender):
        return None
    body = header_match.group("body").strip()
    if (
        not body
        or _HOOK_INJECTED_RE.match(body)
        or body.startswith(("[Sulde", "[sulde-kb]", "[sulde-mem]"))
        or _NON_TASK_BODY_RE.match(body)
    ):
        return None
    capped = body[:MAX_ANCHOR_TEXT_CHARS].strip()
    return (sender, capped) if capped else None


def _anchor_path_is_unsafe(path: Path) -> bool:
    if _PATH_GUARD.is_reparse_or_symlink(path) or _PATH_GUARD.is_reparse_or_symlink(path.parent):
        return True
    temp_root = Path(tempfile.gettempdir())
    roots: list[Path] = [temp_root, temp_root.resolve()]
    try:
        home_root = Path.home()
        roots.extend((home_root, home_root.resolve()))
    except (OSError, RuntimeError):
        pass
    stop_at: Path | None = None
    for root in roots:
        try:
            rel = path.relative_to(root)
        except ValueError:
            continue
        stop_at = (
            root
            if not rel.parts
            else ((root / rel.parts[0]) if _PATH_GUARD.is_reparse_or_symlink(root) else root)
        )
        break
    return _PATH_GUARD.has_symlink_ancestor(path, stop_at=stop_at)


def _read_anchor_line_chunks(path: Path) -> list[bytes] | None:
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
        | (0 if os.name == "nt" else os.O_NONBLOCK)
    )
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or _PATH_GUARD.is_reparse_or_symlink(path):
            return None
        file_size = st.st_size
        if file_size <= 0:
            return None
        with os.fdopen(fd, "rb", closefd=False) as stream:
            if file_size <= ANCHOR_HEAD_BYTES + ANCHOR_TAIL_BYTES:
                return stream.read(ANCHOR_HEAD_BYTES + ANCHOR_TAIL_BYTES).splitlines()
            head_raw = stream.read(ANCHOR_HEAD_BYTES)
            last_nl = head_raw.rfind(b"\n")
            head_lines = head_raw[: last_nl + 1].splitlines() if last_nl != -1 else []
            tail_start = max(0, file_size - ANCHOR_TAIL_BYTES - 1)
            stream.seek(tail_start)
            tail_raw = stream.read(ANCHOR_TAIL_BYTES + 1)
            first_nl = tail_raw.find(b"\n")
            tail_lines = tail_raw[first_nl + 1 :].splitlines() if first_nl != -1 else []
            return head_lines + tail_lines
    except OSError:
        return None
    finally:
        os.close(fd)


def _parse_anchor_step(record: dict[str, Any]) -> int | None:
    step = record.get("step_index")
    if isinstance(step, int) and not isinstance(step, bool) and step >= 0:
        return step
    return None


def _update_anchor_from_row(
    raw_line: bytes,
    latest_user: dict[str, Any] | None,
    latest_msg: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if not raw_line or (b"USER_INPUT" not in raw_line and b"SYSTEM_MESSAGE" not in raw_line):
        return latest_user, latest_msg
    try:
        record = json.loads(raw_line.decode("utf-8", errors="replace"))
    except ValueError:
        return latest_user, latest_msg
    if not is_agy_record(record):
        return latest_user, latest_msg
    step_index = _parse_anchor_step(record)
    if step_index is None:
        return latest_user, latest_msg
    rec_type = str(record.get("type") or "")
    source = str(record.get("source") or "")
    raw_content = record.get("content")
    if not isinstance(raw_content, str) or not raw_content.strip():
        return latest_user, latest_msg
    if rec_type == "USER_INPUT" and source == "USER_EXPLICIT":
        text = strip_agy_user_wrappers(raw_content)[:MAX_ANCHOR_TEXT_CHARS].strip()
        if text and (latest_user is None or step_index >= latest_user["step_index"]):
            latest_user = {"step_index": step_index, "text": text}
    elif rec_type == "SYSTEM_MESSAGE" and source == "SYSTEM":
        parsed = extract_subagent_message(raw_content)
        if parsed is not None and (latest_msg is None or step_index >= latest_msg["step_index"]):
            latest_msg = {"step_index": step_index, "sender": parsed[0], "text": parsed[1]}
    return latest_user, latest_msg


def _row_has_swarm_marker(raw_line: bytes) -> bool:
    if not raw_line or not _SWARM_MARKER_BYTES_RE.search(raw_line):
        return False
    try:
        record = json.loads(raw_line.decode("utf-8", errors="replace"))
    except ValueError:
        return False
    return is_agy_record(record)


def extract_latest_turn_anchor(transcript_path: Path) -> dict[str, Any] | None:
    """Bounded, path_guard-safe scan returning latest USER_INPUT, subagent [Message], and swarm flag."""
    if not isinstance(transcript_path, (str, os.PathLike)):
        return None
    try:
        path = Path(transcript_path)
        if _anchor_path_is_unsafe(path):
            return None
    except (OSError, ValueError):
        return None
    raw_lines = _read_anchor_line_chunks(path)
    if not raw_lines:
        return None
    latest_user: dict[str, Any] | None = None
    latest_msg: dict[str, Any] | None = None
    has_swarm_marker = False
    for raw_line in raw_lines:
        if not has_swarm_marker and _row_has_swarm_marker(raw_line):
            has_swarm_marker = True
        latest_user, latest_msg = _update_anchor_from_row(raw_line, latest_user, latest_msg)
    if latest_user is None and latest_msg is None and not has_swarm_marker:
        return None
    return {
        "latest_user_input": latest_user,
        "latest_message": latest_msg,
        "has_swarm_marker": has_swarm_marker,
    }
