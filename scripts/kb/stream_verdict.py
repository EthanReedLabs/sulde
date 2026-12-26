"""Managed run re-entry guard, AGY stream-json framing, and strict terminal verdict verifier."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
from typing import Any, Mapping

MANAGED_RUN_ID_ENV = "SULDE_MANAGED_RUN_ID"

_SOFT_DENY_PATTERNS = (
    re.compile(r"\bpermission\s+(?:denied|refused|blocked|rejected)\b", re.IGNORECASE),
    re.compile(r"\bapproval\s+(?:required|denied|refused|rejected)\b", re.IGNORECASE),
    re.compile(r"\bcannot\s+proceed\s+without\s+(?:user\s+)?(?:permission|approval)\b", re.IGNORECASE),
    re.compile(r"(?:权限被拒绝|未获得用户授权|宿主拒绝执行)"),
)
_AGY_SUCCESS_STATUSES = frozenset({"success", "ok", "completed"})
_AGY_ERROR_FINISH_REASONS = frozenset({"error", "failed", "denied", "cancelled", "canceled", "timeout"})


class ManagedReentryError(RuntimeError):
    """Raised when a managed child process attempts to re-enter agent-runtime."""


def check_reentry_guard(environment: Mapping[str, str] | None = None) -> None:
    """Block recursive re-entry when already executing inside a Sulde managed run."""
    env = os.environ if environment is None else environment
    active_run_id = str(env.get(MANAGED_RUN_ID_ENV) or "").strip()
    if active_run_id:
        raise ManagedReentryError(
            f"recursive managed run blocked: {MANAGED_RUN_ID_ENV}={active_run_id!r} is already active"
        )


def _has_soft_deny(text: str) -> bool:
    if not text:
        return False
    return any(pattern.search(text) for pattern in _SOFT_DENY_PATTERNS)


def format_agy_user_frame(prompt: str) -> str:
    """Encode a prompt as one AGY 1.5.x stream-json NDJSON user turn frame."""
    return (
        json.dumps(
            {"event": "user", "message": {"role": "user", "content": prompt}},
            ensure_ascii=False,
        )
        + "\n"
    )


def format_managed_stdin(provider: str, prompt: str) -> str:
    """Format managed-run stdin for the selected provider without altering Claude/Codex."""
    if provider == "agy":
        return format_agy_user_frame(prompt)
    return prompt


def _extract_assistant_chunks(obj: Mapping[str, Any], chunks: list[str]) -> None:
    msg = obj.get("message")
    if isinstance(msg, Mapping):
        content = msg.get("content")
        if isinstance(content, str) and content:
            chunks.append(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, Mapping) and isinstance(block.get("text"), str):
                    chunks.append(block["text"])
    elif isinstance(obj.get("text"), str):
        chunks.append(obj["text"])


def extract_stream_delta_text(record: Mapping[str, Any]) -> str:
    """Extract streamed agent_response text_delta from one AGY step_update event."""
    if record.get("event") != "step_update":
        return ""
    step = record.get("step_update")
    if not isinstance(step, Mapping) or step.get("step_type") != "agent_response":
        return ""
    delta = step.get("text_delta")
    return delta if isinstance(delta, str) else ""


def extract_stream_result_text(record: Mapping[str, Any], *, provider: str) -> str | None:
    """Extract terminal result text from one parsed stream-json event line."""
    if provider == "agy":
        if (record.get("event") or record.get("type")) != "result":
            return None
        inner = record.get("result")
        if isinstance(inner, Mapping):
            for key in ("response", "result", "text"):
                val = inner.get(key)
                if isinstance(val, str) and val:
                    return val
            return None
        for key in ("result", "response", "text"):
            val = record.get(key)
            if isinstance(val, str) and val:
                return val
        return None
    if record.get("type") == "result" and isinstance(record.get("result"), str):
        return record["result"]
    return None


def _mapping_has_agy_error(obj: Mapping[str, Any]) -> bool:
    if obj.get("is_error") is True:
        return True
    if str(obj.get("subtype") or "").strip().lower().startswith("error"):
        return True
    status = str(obj.get("status") or "").strip().lower()
    if status and status not in _AGY_SUCCESS_STATUSES:
        return True
    finished = str(obj.get("finished_reason") or "").strip().lower()
    if finished and (finished.startswith("error") or finished in _AGY_ERROR_FINISH_REASONS):
        return True
    error_field = obj.get("error")
    return bool(error_field) and error_field is not False


def _is_agy_error_result(obj: Mapping[str, Any]) -> bool:
    if _mapping_has_agy_error(obj):
        return True
    inner = obj.get("result")
    return isinstance(inner, Mapping) and _mapping_has_agy_error(inner)


def _count_permission_denials(obj: Mapping[str, Any]) -> int:
    total = 0
    for candidate in (obj, obj.get("result"), obj.get("step_update")):
        if isinstance(candidate, Mapping):
            denials = candidate.get("permission_denials")
            if isinstance(denials, list) and len(denials) > 0:
                total += len(denials)
    return total


def _normalize_canonical_report_text(text: str) -> str:
    if not text:
        return ""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
    return (normalized + "\n") if normalized else ""


def _parse_stream_json_file(events_path: Path | None, *, provider: str = "claude") -> dict[str, Any]:
    if events_path is None or not events_path.is_file():
        return {"ok": False, "reason": "missing_stream_json_events", "malformed_lines": 0}
    try:
        raw_lines = events_path.read_text(encoding="utf-8", errors="strict").splitlines()
    except (OSError, UnicodeError) as error:
        return {
            "ok": False,
            "reason": f"unreadable_stream_json:{type(error).__name__}",
            "malformed_lines": 0,
        }

    malformed = 0
    terminal_results: list[dict[str, Any]] = []
    error_events: list[dict[str, Any]] = []
    assistant_chunks: list[str] = []
    stream_denials = 0
    for line in raw_lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except ValueError:
            malformed += 1
            continue
        if not isinstance(obj, dict):
            malformed += 1
            continue
        stream_denials += _count_permission_denials(obj)
        kind = (obj.get("event") or obj.get("type")) if provider == "agy" else obj.get("type")
        if kind == "result":
            terminal_results.append(obj)
        elif kind == "error":
            error_events.append(obj)
        elif provider == "agy" and kind == "step_update":
            delta = extract_stream_delta_text(obj)
            if delta:
                assistant_chunks.append(delta)
        elif kind == "assistant":
            _extract_assistant_chunks(obj, assistant_chunks)

    if malformed > 0:
        return {"ok": False, "reason": "malformed_stream_json", "malformed_lines": malformed}
    if not terminal_results:
        return {"ok": False, "reason": "missing_terminal_result", "malformed_lines": 0}
    return {
        "ok": True,
        "terminal_results": terminal_results,
        "error_events": error_events,
        "assistant_text": "".join(assistant_chunks),
        "stream_denials": stream_denials,
    }


def verify_claude_stream_json(
    events_path: Path | None,
    *,
    exit_code: int,
) -> dict[str, Any]:
    """Strictly verify a Claude stream-json event file for truthful completion.

    Scoped exclusively to Claude ``stream-json`` runs (never applied to Codex
    JSONL where ``turn.completed`` + ``--output-last-message`` is authoritative).
    Detects:
      - malformed JSON lines
      - missing terminal ``{"type": "result"}`` event
      - ``is_error: true`` or error status in terminal result
      - ``exit 0`` carrying embedded permission soft-deny in result/permission_denials
    """
    parsed = _parse_stream_json_file(events_path, provider="claude")
    if not parsed["ok"]:
        return parsed

    final = parsed["terminal_results"][-1]
    if final.get("is_error") is True or str(final.get("subtype") or "").startswith("error"):
        return {"ok": False, "reason": "stream_result_is_error", "malformed_lines": 0}
    denials = final.get("permission_denials")
    if isinstance(denials, list) and len(denials) > 0:
        return {
            "ok": False,
            "reason": "permission_soft_deny",
            "permission_denials": len(denials),
            "malformed_lines": 0,
        }
    result_text = str(final.get("result") or "")
    if exit_code == 0 and _has_soft_deny(result_text):
        return {"ok": False, "reason": "permission_soft_deny", "malformed_lines": 0}
    return {"ok": True, "reason": "verified", "malformed_lines": 0}


def verify_agy_stream_json(
    events_path: Path | None,
    *,
    exit_code: int,
) -> dict[str, Any]:
    """Strictly verify an AGY stream-json event file for truthful completion.

    Supports live AGY 1.5.x ``"event"``-keyed NDJSON (``init``, ``step_update``,
    ``result`` with nested ``result`` object) as well as legacy ``"type"``-keyed
    streams. Detects missing/unreadable/non-UTF-8 files, malformed/non-object
    lines, missing terminal result, error events or non-SUCCESS results, and
    ``exit 0`` permission soft-denials.
    """
    parsed = _parse_stream_json_file(events_path, provider="agy")
    if not parsed["ok"]:
        return parsed

    terminal_results = parsed["terminal_results"]
    if parsed.get("error_events") or any(_is_agy_error_result(row) for row in terminal_results):
        return {"ok": False, "reason": "stream_result_is_error", "malformed_lines": 0}

    total_denials = int(parsed.get("stream_denials") or 0)
    if total_denials > 0:
        return {
            "ok": False,
            "reason": "permission_soft_deny",
            "permission_denials": total_denials,
            "malformed_lines": 0,
        }

    final = terminal_results[-1]
    result_text = extract_stream_result_text(final, provider="agy") or ""
    assistant_text = str(parsed.get("assistant_text") or "")
    final_text = result_text if result_text else assistant_text

    if exit_code == 0 and (_has_soft_deny(final_text) or _has_soft_deny(assistant_text)):
        return {"ok": False, "reason": "permission_soft_deny", "malformed_lines": 0}

    return {
        "ok": True,
        "reason": "verified",
        "malformed_lines": 0,
        "final_text": _normalize_canonical_report_text(final_text),
    }


def verify_provider_stream_json(
    provider: str,
    events_path: Path | None,
    *,
    exit_code: int,
) -> dict[str, Any]:
    """Dispatch strict stream-json verification for supported stream-json providers."""
    if provider == "claude":
        return verify_claude_stream_json(events_path, exit_code=exit_code)
    if provider == "agy":
        return verify_agy_stream_json(events_path, exit_code=exit_code)
    return {"ok": False, "reason": f"unsupported_stream_verdict_provider:{provider}", "malformed_lines": 0}


def extract_provider_report_text(
    provider: str,
    events_path: Path,
    streamed_final_message: str,
) -> str:
    """Extract canonical LF report text for a stream-json provider without fabricating on corrupt streams."""
    if provider != "agy":
        return streamed_final_message
    parsed = _parse_stream_json_file(events_path, provider="agy")
    if not parsed["ok"]:
        return ""
    if parsed.get("error_events") or any(_is_agy_error_result(row) for row in parsed["terminal_results"]):
        return ""
    if streamed_final_message:
        return _normalize_canonical_report_text(streamed_final_message)
    final = parsed["terminal_results"][-1]
    extracted = extract_stream_result_text(final, provider="agy")
    if extracted:
        return _normalize_canonical_report_text(extracted)
    return _normalize_canonical_report_text(str(parsed.get("assistant_text") or ""))


def resolve_agy_report_to_write(
    events_path: Path,
    *,
    final_message: str,
    observed_status: str,
) -> str | None:
    """Return canonical LF report text to persist for AGY, or None when interrupted/corrupt."""
    if observed_status in {"timeout", "paused", "awaiting_human"} or not events_path.is_file():
        return None
    extracted = extract_provider_report_text("agy", events_path, final_message)
    return extracted or None
