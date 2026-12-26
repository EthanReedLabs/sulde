"""Shared append and classification contract for recall-log.jsonl."""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal


LOG_FILENAME = "recall-log.jsonl"

_COMMON_FIELDS = {
    "ts",
    "cwd",
    "query_head",
    "platform",
    "top_scores",
    "injected",
}
_VALID_SOURCE_HOSTS = {"claude", "codex", "agy", "unknown"}
VALID_DROP_REASONS = frozenset(
    {
        "below_threshold",
        "margin_ambiguous",
        "route_negative_boundary",
        "inconclusive_only",
        "dedup_suppressed",
        "budget_exceeded",
        "readonly_suppressed",
        "trivial_or_noise",
        "no_candidates",
        "project_group_isolated",
        "content_too_short",
        "superseded_or_retracted",
        "cross_stack_filtered",
        "cli_timeout",
        "cli_failed",
        "invalid_output",
    }
)
_KB_REQUIRED_FIELDS = _COMMON_FIELDS | {"source", "cli_status"}
_KB_OPTIONAL_FIELDS = {"cli_detail", "source_host", "drop_reason", "session_id", "elapsed_ms"}
_SOURCE_FIELD = {"source"}
_CLASSIFIED_KB_REQUIRED_FIELDS = _COMMON_FIELDS | _SOURCE_FIELD
_CLASSIFIED_KB_FIELDS = _CLASSIFIED_KB_REQUIRED_FIELDS | {
    "cli_status",
    "cli_detail",
    "source_host",
    "drop_reason",
    "session_id",
    "elapsed_ms",
}
_MEM_ENVELOPE_FIELDS = {"session_id", "channel", "opportunity_id"}
_MEM_HOST_FIELD = {"source_host"}
_MEM_OPTIONAL_FIELDS = {"drop_reason", "elapsed_ms"}
_CLASSIFIED_MEM_REQUIRED_FIELDS = _COMMON_FIELDS | _SOURCE_FIELD
_LEGACY_MEM_FIELDS = _CLASSIFIED_MEM_REQUIRED_FIELDS | _MEM_ENVELOPE_FIELDS
_MEM_FIELDS = _LEGACY_MEM_FIELDS | _MEM_HOST_FIELD
_CLASSIFIED_MEM_FIELDS = _MEM_FIELDS | _MEM_OPTIONAL_FIELDS
_LEGACY_KB_OPTIONAL_FIELDS = {"cli_status", "cli_detail"}
_OPPORTUNITY_ID_RE = re.compile(r"^[0-9a-f]{20}$")


def _timestamp_is_aware_iso(value: Any) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError, OverflowError):
        return False
    return (
        parsed.tzinfo is not None
        and parsed.utcoffset() is not None
        and parsed.utcoffset() == timedelta(0)
    )


def _is_finite_number(value: Any) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    try:
        return math.isfinite(value)
    except (TypeError, ValueError, OverflowError):
        return False


def _valid_common(row: dict[str, Any]) -> bool:
    return (
        _timestamp_is_aware_iso(row.get("ts"))
        and isinstance(row.get("cwd"), str)
        and isinstance(row.get("query_head"), str)
        and len(row["query_head"]) <= 40
        and (row.get("platform") is None or isinstance(row.get("platform"), str))
        and isinstance(row.get("top_scores"), list)
        and all(_is_finite_number(score) for score in row["top_scores"])
        and isinstance(row.get("injected"), list)
    )


def _valid_cli_fields(row: dict[str, Any], *, required: bool) -> bool:
    status = row.get("cli_status")
    if required and (not isinstance(status, str) or not status):
        return False
    if "cli_status" in row and (not isinstance(status, str) or not status):
        return False
    detail = row.get("cli_detail")
    return "cli_detail" not in row or (
        isinstance(detail, str) and len(detail) <= 500
    )


def _opportunity_id(
    channel: str,
    session_id: str,
    cwd: str,
    timestamp: str,
) -> str:
    return hashlib.sha256(
        f"{channel}\0{session_id}\0{cwd}\0{timestamp}".encode("utf-8")
    ).hexdigest()[:20]


def _valid_source_host(row: dict[str, Any]) -> bool:
    return (
        "source_host" not in row
        or row.get("source_host") in _VALID_SOURCE_HOSTS
    )


def _valid_kb_session_id(row: dict[str, Any]) -> bool:
    if "session_id" not in row:
        return True
    val = row.get("session_id")
    return (
        isinstance(val, str)
        and 0 < len(val) <= 256
        and bool(val.strip())
        and not any(ord(ch) < 32 or ord(ch) == 127 for ch in val)
    )


def _valid_drop_reason(row: dict[str, Any]) -> bool:
    if "drop_reason" not in row:
        return True
    reason = row.get("drop_reason")
    injected = row.get("injected")
    return (
        isinstance(reason, str)
        and reason in VALID_DROP_REASONS
        and isinstance(injected, list)
        and not injected
    )


def _valid_elapsed_ms(row: dict[str, Any]) -> bool:
    if "elapsed_ms" not in row:
        return True
    val = row.get("elapsed_ms")
    return type(val) is int and val >= 0


def _valid_mem_envelope(row: dict[str, Any]) -> bool:
    return (
        _MEM_ENVELOPE_FIELDS <= set(row)
        and isinstance(row.get("session_id"), str)
        and isinstance(row.get("channel"), str)
        and isinstance(row.get("opportunity_id"), str)
        and _OPPORTUNITY_ID_RE.fullmatch(row["opportunity_id"]) is not None
        and _valid_source_host(row)
        and row["opportunity_id"]
        == _opportunity_id(
            row["channel"], row["session_id"], row["cwd"], row["ts"]
        )
    )


def classify_recall_source(row: Any) -> Literal["kb", "mem"] | None:
    """Classify a current or historical row without upgrading its contract.

    Explicit invalid sources never fall back to shape inference.  A historical mem
    v0 row remains a mem row even though it lacks the current adoption envelope.
    Source-less rows are accepted only when they exactly match the old KB writer.
    """
    if not isinstance(row, dict):
        return None
    if "source" in row:
        source = row.get("source")
        if source == "kb":
            if not (
                _CLASSIFIED_KB_REQUIRED_FIELDS
                <= set(row)
                <= _CLASSIFIED_KB_FIELDS
                and _valid_common(row)
                and _valid_cli_fields(row, required=False)
                and _valid_source_host(row)
                and _valid_kb_session_id(row)
                and _valid_drop_reason(row)
                and _valid_elapsed_ms(row)
                and all(isinstance(value, str) for value in row["injected"])
            ):
                return None
            return "kb"
        if source == "mem":
            if not (
                _CLASSIFIED_MEM_REQUIRED_FIELDS
                <= set(row)
                <= _CLASSIFIED_MEM_FIELDS
                and _valid_common(row)
                and _valid_source_host(row)
                and _valid_drop_reason(row)
                and _valid_elapsed_ms(row)
                and all(
                    isinstance(value, int) and not isinstance(value, bool)
                    for value in row["injected"]
                )
            ):
                return None
            return "mem"
        return None

    fields = set(row)
    if not (
        _COMMON_FIELDS <= fields <= _COMMON_FIELDS | _LEGACY_KB_OPTIONAL_FIELDS
        and _valid_common(row)
        and _valid_cli_fields(row, required=False)
        and all(isinstance(value, str) for value in row["injected"])
    ):
        return None
    return "kb"


def validate_current_recall_record(row: Any) -> bool:
    """Validate the strict contract emitted by current production writers."""
    if not isinstance(row, dict):
        return False
    if row.get("source") == "kb":
        return (
            _KB_REQUIRED_FIELDS
            <= set(row)
            <= _KB_REQUIRED_FIELDS | _KB_OPTIONAL_FIELDS
            and _valid_common(row)
            and _valid_cli_fields(row, required=True)
            and _valid_source_host(row)
            and _valid_kb_session_id(row)
            and _valid_drop_reason(row)
            and _valid_elapsed_ms(row)
            and all(isinstance(value, str) for value in row["injected"])
        )
    if row.get("source") == "mem":
        return (
            _MEM_FIELDS
            <= set(row)
            <= _MEM_FIELDS | _MEM_OPTIONAL_FIELDS
            and _valid_common(row)
            and _valid_drop_reason(row)
            and _valid_elapsed_ms(row)
            and all(
                isinstance(value, int) and not isinstance(value, bool)
                for value in row["injected"]
            )
            and _valid_mem_envelope(row)
        )
    return False


def mem_recall_opportunity_key(row: Any) -> str | None:
    """Return an eligible v1 ID or the timestamp fallback for a mem v0 row."""
    if classify_recall_source(row) != "mem":
        return None
    envelope_fields = _MEM_ENVELOPE_FIELDS & set(row)
    if not envelope_fields:
        return f"legacy:{row['ts']}"
    if envelope_fields != _MEM_ENVELOPE_FIELDS or not _valid_mem_envelope(row):
        return None
    return row["opportunity_id"]


_ENSURED_DIRS: set[str] = set()
_ENSURED_DIRS_CAP = 64


def _ensure_parent_dir(parent: Path) -> str:
    key = str(parent)
    if key not in _ENSURED_DIRS:
        parent.mkdir(parents=True, exist_ok=True)
        if len(_ENSURED_DIRS) >= _ENSURED_DIRS_CAP:
            _ENSURED_DIRS.clear()
        _ENSURED_DIRS.add(key)
    return key


def _write_record_line(home: Any, record: dict[str, Any]) -> bool:
    path = Path(home) / LOG_FILENAME
    encoded = json.dumps(
        record,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    )
    dir_key = _ensure_parent_dir(path.parent)
    try:
        with path.open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(encoded + "\n")
    except FileNotFoundError:
        _ENSURED_DIRS.discard(dir_key)
        _ensure_parent_dir(path.parent)
        with path.open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(encoded + "\n")
    return True


def _append(home: Any, record: dict[str, Any]) -> bool:
    try:
        if not validate_current_recall_record(record):
            return False
        return _write_record_line(home, record)
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return False


def _append_fast(home: Any, record: dict[str, Any]) -> bool:
    """Validate caller-supplied fields with full parity and append without ISO re-parse."""
    try:
        source = record.get("source")
        cwd = record.get("cwd")
        platform = record.get("platform")
        top_scores = record.get("top_scores")
        injected = record.get("injected")
        if (
            not isinstance(cwd, str)
            or (platform is not None and not isinstance(platform, str))
            or not isinstance(top_scores, list)
            or not all(_is_finite_number(score) for score in top_scores)
            or not isinstance(injected, list)
        ):
            return False
        if "drop_reason" in record:
            reason = record.get("drop_reason")
            if not isinstance(reason, str) or reason not in VALID_DROP_REASONS or injected:
                return False
        if not _valid_elapsed_ms(record):
            return False
        if source == "kb":
            cli_status = record.get("cli_status")
            if (
                not isinstance(cli_status, str)
                or not cli_status
                or not all(isinstance(value, str) for value in injected)
            ):
                return False
        elif source == "mem":
            if not all(isinstance(value, int) and not isinstance(value, bool) for value in injected):
                return False
        else:
            return False
        return _write_record_line(home, record)
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return False


def append_kb_recall(
    home: Any,
    *,
    cwd: Any,
    query: Any,
    platform: Any,
    top_scores: Any,
    injected: Any,
    cli_status: Any,
    cli_detail: Any = "",
    source_host: Any = None,
    drop_reason: Any = None,
    session_id: Any = None,
    elapsed_ms: int | None = None,
) -> bool:
    """Append one strict KB row without allowing logging failure to escape."""
    try:
        if not isinstance(query, str) or not isinstance(cli_detail, str):
            return False
        if elapsed_ms is not None and (type(elapsed_ms) is not int or elapsed_ms < 0):
            return False
        if source_host is not None and (
            not isinstance(source_host, str)
            or source_host not in _VALID_SOURCE_HOSTS
        ):
            return False
        if drop_reason is not None and (
            not isinstance(drop_reason, str)
            or drop_reason not in VALID_DROP_REASONS
        ):
            return False
        if session_id is not None:
            if not isinstance(session_id, str):
                return False
            if session_id != "" and (
                len(session_id) > 256
                or not session_id.strip()
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in session_id)
            ):
                return False
        record: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "cwd": cwd,
            "query_head": query[:40],
            "platform": platform,
            "top_scores": top_scores,
            "injected": injected,
            "source": "kb",
            "cli_status": cli_status,
        }
        if cli_detail:
            record["cli_detail"] = cli_detail[-500:]
        if source_host is not None:
            record["source_host"] = source_host
        if drop_reason is not None:
            record["drop_reason"] = drop_reason
        if session_id:
            record["session_id"] = session_id
        if elapsed_ms is not None:
            record["elapsed_ms"] = elapsed_ms
        return _append_fast(home, record)
    except Exception:
        return False


def append_mem_recall(
    home: Any,
    *,
    cwd: Any,
    query: Any,
    top_scores: Any,
    injected: Any,
    session_id: Any,
    channel: Any,
    source_host: Any = "unknown",
    drop_reason: Any = None,
    elapsed_ms: int | None = None,
) -> bool:
    """Append one strict memory row and preserve its stable opportunity ID scheme."""
    try:
        if elapsed_ms is not None and (type(elapsed_ms) is not int or elapsed_ms < 0):
            return False
        if not isinstance(query, str) or not all(
            isinstance(value, str)
            for value in (cwd, session_id, channel, source_host)
        ):
            return False
        if source_host == "unknown" and channel in {"claude", "codex", "agy"}:
            source_host = channel
        if source_host not in _VALID_SOURCE_HOSTS:
            return False
        if drop_reason is not None and (
            not isinstance(drop_reason, str)
            or drop_reason not in VALID_DROP_REASONS
        ):
            return False
        timestamp = datetime.now(timezone.utc).isoformat()
        record: dict[str, Any] = {
            "ts": timestamp,
            "cwd": cwd,
            "query_head": query[:40],
            "platform": None,
            "top_scores": top_scores,
            "injected": injected,
            "source": "mem",
            "session_id": session_id,
            "channel": channel,
            "source_host": source_host,
            "opportunity_id": _opportunity_id(channel, session_id, cwd, timestamp),
        }
        if drop_reason is not None:
            record["drop_reason"] = drop_reason
        if elapsed_ms is not None:
            record["elapsed_ms"] = elapsed_ms
        return _append_fast(home, record)
    except Exception:
        return False
