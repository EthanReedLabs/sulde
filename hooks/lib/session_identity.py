"""Canonical host-qualified identities for shared Sulde sessions."""

from __future__ import annotations

import os
import re
from typing import Any, Mapping


HOSTS = ("claude", "codex", "agy")
SOURCE_HOSTS = (*HOSTS, "import", "unknown")
_ROLLOUT_PREFIX_RE = re.compile(
    r"^rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-(.+)$",
    re.IGNORECASE,
)
_SAFE_STEM_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{5,127}$")
_GENERIC_TRANSCRIPT_STEMS = frozenset({
    "transcript",
    "transcript_full",
    "messages",
    "history",
    "session",
    "sessions",
    "log",
    "logs",
    "events",
    "rollout",
    "index",
    "tmp",
})


def normalize_source_host(value: Any) -> str:
    """Return a supported provenance value without trusting arbitrary clients."""
    normalized = str(value or "").strip().lower()
    return normalized if normalized in SOURCE_HOSTS else "unknown"


def _nested_session_id(data: Mapping[str, Any]) -> str:
    nested_specs = (
        ("session", ("id", "session_id", "sessionId")),
        ("metadata", ("session_id", "sessionId", "conversation_id", "conversationId")),
    )
    for container_key, field_keys in nested_specs:
        container = data.get(container_key)
        if not isinstance(container, Mapping):
            continue
        for key in field_keys:
            raw_val = container.get(key)
            if isinstance(raw_val, str) or (isinstance(raw_val, int) and not isinstance(raw_val, bool)):
                text = str(raw_val).strip()
                if text:
                    return text
    return ""


def infer_source_host(
    payload: Mapping[str, Any] | None = None,
    *,
    default_host: str | None = None,
) -> str:
    """Infer normalized host provenance (claude/codex/agy) from payload, session prefix, and env."""
    data = payload if isinstance(payload, Mapping) else {}
    for key in ("client", "source_host", "provider", "channel"):
        candidate = str(data.get(key) or "").strip().lower()
        if candidate in HOSTS:
            return candidate
    sid_candidates = [
        data.get(key)
        for key in ("session_id", "sessionId", "conversation_id", "conversationId", "thread_id", "threadId")
    ]
    sid_candidates.append(_nested_session_id(data))
    for item in sid_candidates:
        raw = str(item or "").strip().lower()
        if not raw:
            continue
        for host in HOSTS:
            if raw.startswith(f"{host}:") or raw.startswith(f"{host}_"):
                return host
    env_provider = str(os.environ.get("SULDE_HOST_PROVIDER") or "").strip().lower()
    if env_provider in HOSTS:
        return env_provider
    if os.environ.get("ANTIGRAVITY_CONVERSATION_ID"):
        return "agy"
    if os.environ.get("CODEX_THREAD_ID"):
        return "codex"
    if any(
        os.environ.get(var)
        for var in (
            "CLAUDE_PROJECT_DIR",
            "CLAUDECODE",
            "CLAUDE_SESSION_ID",
            "CLAUDE_CONVERSATION_ID",
            "CLAUDE_CODE_SESSION_ID",
            "CLAUDE_CODE_ENTRYPOINT",
        )
    ):
        return "claude"
    if default_host is not None:
        normalized_default = normalize_source_host(default_host)
        if normalized_default in HOSTS:
            return normalized_default
    return "unknown"


def _safe_transcript_stem(raw_path: Any) -> str:
    text = str(raw_path or "").strip()
    if not text:
        return ""
    name = text.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    stem = name.rsplit(".", 1)[0] if "." in name else name
    match = _ROLLOUT_PREFIX_RE.match(stem)
    if match:
        stem = match.group(1)
    if not stem or stem.lower() in _GENERIC_TRANSCRIPT_STEMS:
        return ""
    return stem if _SAFE_STEM_RE.fullmatch(stem) else ""


def resolve_payload_session_identity(
    payload: Mapping[str, Any] | None,
    *,
    default_host: str | None = None,
) -> tuple[str | None, str]:
    """Resolve canonical (session_id_or_None, source_host) across Claude/Codex/AGY payloads."""
    data = payload if isinstance(payload, Mapping) else {}
    inferred_host = infer_source_host(data, default_host=default_host)
    raw_sid = ""
    for key in ("session_id", "sessionId", "conversation_id", "conversationId", "thread_id", "threadId"):
        val = data.get(key)
        if isinstance(val, str) or (isinstance(val, int) and not isinstance(val, bool)):
            text = str(val).strip()
            if text:
                raw_sid = text
                break
    if not raw_sid:
        raw_sid = _nested_session_id(data)
    if not raw_sid:
        if inferred_host == "agy":
            raw_sid = str(os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or "").strip()
        elif inferred_host == "codex":
            raw_sid = str(os.environ.get("CODEX_THREAD_ID") or "").strip()
        elif inferred_host == "claude":
            raw_sid = str(
                os.environ.get("CLAUDE_SESSION_ID")
                or os.environ.get("CLAUDE_CONVERSATION_ID")
                or os.environ.get("CLAUDE_CODE_SESSION_ID")
                or ""
            ).strip()
    if not raw_sid:
        raw_sid = _safe_transcript_stem(
            data.get("transcript_path") or data.get("transcriptPath") or ""
        )
    norm_sid, resolved_host = normalize_session_identity(raw_sid, inferred_host)
    if resolved_host not in {"claude", "codex", "agy", "unknown"}:
        resolved_host = "unknown"
    cleaned_sid = "".join(
        ch for ch in norm_sid if ord(ch) >= 32 and ord(ch) != 127
    ).strip()[:256]
    return (cleaned_sid or None), resolved_host


def normalize_session_identity(
    session_id: Any,
    source_host: Any = "unknown",
) -> tuple[str, str]:
    """Return ``(host-qualified session ID, authoritative source host)``.

    ``claude_`` and ``codex_`` are accepted only as legacy spellings.  An
    existing host prefix is authoritative; this prevents a malformed adapter
    hint from relabelling an already-qualified session.
    """
    raw = str(session_id or "").strip()
    declared = normalize_source_host(source_host)
    if not raw:
        return "", declared

    for host in HOSTS:
        for separator in (":", "_"):
            prefix = f"{host}{separator}"
            if raw.startswith(prefix) and len(raw) > len(prefix):
                return f"{host}:{raw[len(prefix):]}", host

    if declared in HOSTS:
        return f"{declared}:{raw}", declared
    return raw, declared
