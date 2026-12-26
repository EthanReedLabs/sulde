"""Pure zero-I/O memory ingest hygiene: envelope stripping, blurb filtering, and legacy shield.

Strips ONLY edge-anchored (leading ``\\A`` and trailing ``\\Z``) host/Orca envelopes and
Orca MEMORY.md/SOUL.md diff blocks while preserving interior prose and markdown code
fences byte-for-byte.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import importlib.util
from pathlib import Path
import re
import sys
from typing import Any

try:
    from sulde.advisory import host_envelope as _HOST_ENVELOPE
except (ImportError, ModuleNotFoundError):
    _he_path = Path(__file__).resolve().parents[2] / "sulde" / "advisory" / "host_envelope.py"
    _he_spec = importlib.util.spec_from_file_location("_sulde_local_host_envelope", _he_path)
    if _he_spec is None or _he_spec.loader is None:
        raise ImportError(f"cannot load host_envelope: {_he_path}")
    _HOST_ENVELOPE = importlib.util.module_from_spec(_he_spec)
    sys.modules.setdefault(_he_spec.name, _HOST_ENVELOPE)
    _he_spec.loader.exec_module(_HOST_ENVELOPE)

MAX_ENVELOPE_ITERATIONS = 16
MAX_ENVELOPE_SCAN_CHARS = _HOST_ENVELOPE.MAX_ENVELOPE_SCAN_CHARS
TRANSITION_BLURB_MAX_CHARS = 180
MIN_LEGACY_BODY_CHARS = 20
DEDUP_MIN_CHARS = 40
DEDUP_WINDOW_SECONDS = 1800

_LEADING_DIFF_OPEN_RE = re.compile(r"\A(?P<verb>Added|Removed|Updated|Changed):[ \t]*(?:\r?\n[ \t]*)?<<<")
_TRAILING_DIFF_OPEN_RE = re.compile(r"(?:\A|\r?\n)[ \t]*(?P<verb>Added|Removed|Updated|Changed):[ \t]*(?:\r?\n[ \t]*)?<<<")
_ANGLE_CLOSE_LINE_RE = re.compile(r"\r?\n>>>[ \t]*(?=\r?\n|\Z)")
_ANGLE_CLOSE_EOL_RE = re.compile(r">>>[ \t]*(?=\r?\n|\Z)")
_FENCE_LINE_RE = re.compile(r"(?m)^[ \t]*(`{3,}|~{3,})")
_MACHINE_STATUS_LINE_RE = re.compile(
    r"\A(?:ORCA:[A-Z][A-Z0-9_:-]*(?:\b.*|\Z)|TERM_[A-Z0-9_]+(?:\b.*|\Z)|\[ORCA:[A-Z][A-Z0-9_:-]*[^\]]*\])\Z"
)
_TRANSITION_ZH_OPEN_RE = re.compile(
    r"\A(?:正在(?:核对|检查|查看|阅读|读取|分析|整理|验证|运行|执行|准备|启动|拉取|检索|扫描|排查|同步|等待)"
    r"|让我先|我先|我会先|好的[，,、 ]*(?:我现在|我先|接下来)|收到[，,、 ]*(?:我现在|我先|接下来)"
    r"|接下来(?:我会|将)|现在(?:开始|准备))"
)
_TRANSITION_EN_OPEN_RE = re.compile(
    r"\A(?:Let\s+me\s+|I'll\s+|I\s+will\s+|Sure,\s*let's\s+|Running\s+|Checking\s+|Reading\s+"
    r"|Inspecting\s+|Executing\s+|Preparing\s+|Launching\s+|Scanning\s+|Verifying\s+|Waiting\s+for\s+)",
    re.IGNORECASE,
)
_SUBSTANTIVE_EXT_RE = re.compile(
    r"\.(?:py|ts|tsx|js|jsx|md|json|yaml|yml|sql|ps1|sh|toml|go|rs|java|kt|swift)\b", re.IGNORECASE
)
_SUBSTANTIVE_FACT_RE = re.compile(
    r"(?:根因|结论|修复|报错|失败|错误|通过|原因|决策|约束|必须|禁止|回滚|超时|回归|缺陷|泄漏|死锁"
    r"|\b(?:SHA|commit|PASS|FAIL|Error|Exception|Traceback|fixed|root\s+cause)\b|rc=)",
    re.IGNORECASE,
)
_MULTI_SENTENCE_RE = re.compile(r"[。！？!?]|\.\s+\S")
_TRAILING_PUNCT_RE = re.compile(r"[。！？!?.…~～\s]+\Z")


def starts_with_orca_diff(text: Any) -> bool:
    """Return True when text begins with an Orca Added/Removed/Updated/Changed diff marker."""
    return bool(_LEADING_DIFF_OPEN_RE.match(str(text or "").lstrip()[:64]))


def _inside_open_fence(text: str, pos: int) -> bool:
    open_char, open_len = "", 0
    for match in _FENCE_LINE_RE.finditer(text, 0, pos):
        marker = match.group(1)
        ch, length = marker[0], len(marker)
        if not open_char:
            open_char, open_len = ch, length
        elif ch == open_char and length >= open_len:
            open_char, open_len = "", 0
    return bool(open_char)


def _detect_host_envelope_label(text: str) -> str:
    head = text.lstrip()[:256]
    lower_head = head.lower()
    if lower_head.startswith("<additional_metadata>") or text.rstrip().lower().endswith("</additional_metadata>"):
        return "additional_metadata"
    if lower_head.startswith("[system notification - not user input]"):
        return "system_notification"
    if _HOST_ENVELOPE.starts_with_orca_box_mail(head):
        return "orca_box_mail"
    if _HOST_ENVELOPE.starts_with_orca_header(head):
        return "orca_header"
    return "host_envelope"


def _strip_leading_orca_diff(text: str) -> tuple[str, str | None]:
    open_match = _LEADING_DIFF_OPEN_RE.match(text, 0, min(len(text), 64))
    if open_match is None:
        return text, None
    verb, after_open = open_match.group("verb").lower(), open_match.end()
    limit = min(len(text), MAX_ENVELOPE_SCAN_CHARS)
    first_nl = text.find("\n", after_open, limit)
    same_line_close = text.find(">>>", after_open, first_nl if first_nl >= 0 else limit)
    if same_line_close >= 0:
        return text[same_line_close + 3 :].lstrip(), f"orca_diff:{verb}"
    for pattern in (_ANGLE_CLOSE_LINE_RE, _ANGLE_CLOSE_EOL_RE):
        if (close := pattern.search(text, after_open, limit)) is not None:
            return text[close.end() :].lstrip(), f"orca_diff:{verb}"
    return text, None


def _strip_trailing_orca_diff(text: str) -> tuple[str, str | None]:
    if not text.endswith(">>>"):
        return text, None
    close_start = len(text) - 3
    win_start = max(0, close_start - MAX_ENVELOPE_SCAN_CHARS)
    last_open = None
    for match in _TRAILING_DIFF_OPEN_RE.finditer(text, win_start, close_start):
        last_open = match
    if last_open is None or _inside_open_fence(text, last_open.start()):
        return text, None
    if _ANGLE_CLOSE_EOL_RE.search(text, last_open.end(), close_start) is not None:
        return text, None
    return text[: last_open.start()].rstrip(), f"orca_diff:{last_open.group('verb').lower()}"


def strip_ingest_envelopes(text: Any) -> tuple[str, list[str]]:
    """Iteratively strip edge-anchored host envelopes and Orca diff blocks (<= 16 passes)."""
    current = str(text or "").strip()
    if not current:
        return "", []
    stripped: list[str] = []
    for _ in range(MAX_ENVELOPE_ITERATIONS):
        if not current:
            break
        after_host = _HOST_ENVELOPE.strip_host_envelope(current)
        if after_host != current:
            stripped.append(_detect_host_envelope_label(current))
            current = after_host
            continue
        after_lead, lead_label = _strip_leading_orca_diff(current)
        if lead_label is not None:
            stripped.append(lead_label)
            current = after_lead
            continue
        after_tail, tail_label = _strip_trailing_orca_diff(current)
        if tail_label is not None:
            stripped.append(tail_label)
            current = after_tail
            continue
        break
    return current.strip(), stripped


def _is_machine_status_line(line: str) -> bool:
    return bool(_MACHINE_STATUS_LINE_RE.match(line.strip()))


def _is_machine_status_payload(text: str) -> bool:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return bool(lines) and all(_is_machine_status_line(ln) for ln in lines)


def is_transition_blurb(text: str, role: str | None = None) -> bool:
    """Return True ONLY for short single-sentence assistant transition filler with zero facts."""
    if str(role or "").strip().lower() != "assistant":
        return False
    cleaned = str(text or "").strip()
    if not cleaned or "\n" in cleaned or "\r" in cleaned or len(cleaned) > TRANSITION_BLURB_MAX_CHARS:
        return False
    core = _TRAILING_PUNCT_RE.sub("", cleaned)
    if not core or _MULTI_SENTENCE_RE.search(core):
        return False
    if not (_TRANSITION_ZH_OPEN_RE.match(cleaned) or _TRANSITION_EN_OPEN_RE.match(cleaned)):
        return False
    return not ("`" in cleaned or _SUBSTANTIVE_EXT_RE.search(cleaned) or _SUBSTANTIVE_FACT_RE.search(cleaned))


def _hash_collapsed(text: str) -> str:
    collapsed = " ".join(text.split())
    return hashlib.sha256(collapsed.encode("utf-8")).hexdigest() if collapsed else ""


def compute_cleaned_hash(text: Any) -> str:
    """Return SHA-256 hex of envelope-stripped whitespace-collapsed text ('' if empty)."""
    cleaned, _ = strip_ingest_envelopes(text)
    return _hash_collapsed(cleaned)


def _parse_utc_ts(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        aware = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return aware.astimezone(timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def is_within_dedup_window(ts_a: Any, ts_b: Any, *, window_seconds: int = 1800) -> bool:
    """Return True when two timestamps parse cleanly and lie within window_seconds."""
    if window_seconds < 0:
        return False
    dt_a, dt_b = _parse_utc_ts(ts_a), _parse_utc_ts(ts_b)
    if dt_a is None or dt_b is None:
        return False
    return abs((dt_a - dt_b).total_seconds()) <= float(window_seconds)


def recent_user_entries_sql(is_postgres: bool) -> str:
    """Return backend-specific SQL to read the 48 newest user rows for a project."""
    return (
        "SELECT ts, content FROM memory.mem_entries WHERE project = %s AND role = 'user' ORDER BY id DESC LIMIT 48"
        if is_postgres
        else "SELECT ts, content FROM mem_entries WHERE project = ? AND role = 'user' ORDER BY id DESC LIMIT 48"
    )


def index_recent_user_hashes(rows: Any) -> list[tuple[str, str]]:
    """Index fetched (ts, content) rows into (cleaned_hash, ts) pairs with zero I/O."""
    parsed: list[tuple[str, str]] = []
    for row in rows or ():
        row_ts, row_content = (row["ts"], row["content"]) if isinstance(row, dict) or hasattr(row, "keys") else (row[0], row[1])
        cleaned_hash = compute_cleaned_hash(row_content)
        if cleaned_hash:
            parsed.append((cleaned_hash, str(row_ts or "")))
    return parsed


def match_recent_cleaned_duplicate(
    *,
    project: str,
    role: str,
    content: str,
    ts: str,
    batch_cache: dict[tuple[str, str], str],
    recent_hashes: list[tuple[str, str]],
    window_seconds: int = DEDUP_WINDOW_SECONDS,
) -> tuple[bool, str]:
    """Pure in-memory 30m cleaned_hash duplicate check for role=='user' content >= 40 chars."""
    if role != "user" or len(content) < DEDUP_MIN_CHARS:
        return False, ""
    cleaned_hash = compute_cleaned_hash(content)
    if not cleaned_hash:
        return False, ""
    prev_ts = batch_cache.get((project, cleaned_hash))
    if prev_ts is not None and is_within_dedup_window(prev_ts, ts, window_seconds=window_seconds):
        return True, cleaned_hash
    for existing_hash, existing_ts in recent_hashes:
        if existing_hash == cleaned_hash and is_within_dedup_window(existing_ts, ts, window_seconds=window_seconds):
            return True, cleaned_hash
    return False, cleaned_hash


def _sanitize_result(
    keep: bool, content: str, skip_reason: str | None, stripped: list[str], original_chars: int
) -> dict[str, Any]:
    return {
        "keep": keep, "content": content, "skip_reason": skip_reason,
        "stripped_envelopes": stripped, "original_chars": original_chars,
        "cleaned_chars": len(content), "cleaned_hash": _hash_collapsed(content),
    }


def sanitize_for_ingest(text: Any, role: str | None = None) -> dict[str, Any]:
    """Strip ingest envelopes and classify non-substantive pollution before memory.db write."""
    raw = str(text or "")
    orig_len = len(raw)
    norm_role = str(role or "").strip().lower() or None
    if not raw.strip():
        return _sanitize_result(False, "", "empty", [], orig_len)
    cleaned, stripped = strip_ingest_envelopes(raw)
    if not cleaned:
        return _sanitize_result(False, "", "empty_after_envelope_strip" if stripped else "empty", stripped, orig_len)
    if norm_role == "summary":
        return _sanitize_result(True, cleaned, None, stripped, orig_len)
    if cleaned == "NO_REPLY":
        return _sanitize_result(False, "", "no_reply", stripped, orig_len)
    if _is_machine_status_payload(cleaned):
        return _sanitize_result(False, "", "machine_status_header", stripped, orig_len)
    if is_transition_blurb(cleaned, role=norm_role):
        return _sanitize_result(False, "", "transition_blurb", stripped, orig_len)
    return _sanitize_result(True, cleaned, None, stripped, orig_len)


def is_legacy_polluted_row(content: Any, role: str | None = None) -> bool:
    """Return True when a legacy memory.db row is envelope, status, NO_REPLY, or blurb noise."""
    raw = str(content or "").strip()
    if not raw:
        return False
    norm_role = str(role or "").strip().lower() or None
    if raw == "NO_REPLY" or _is_machine_status_payload(raw):
        return True
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if lines and _is_machine_status_line(lines[0]):
        remainder = "\n".join(ln for ln in lines if not _is_machine_status_line(ln)).strip()
        if len(remainder) < MIN_LEGACY_BODY_CHARS:
            return True
    cleaned, stripped = strip_ingest_envelopes(raw)
    body_empty_or_noise = (
        not cleaned or len(cleaned) < MIN_LEGACY_BODY_CHARS
        or cleaned == "NO_REPLY" or _is_machine_status_payload(cleaned)
    )
    if starts_with_orca_diff(raw) or _HOST_ENVELOPE.starts_with_orca_header(raw):
        if not stripped or body_empty_or_noise or starts_with_orca_diff(cleaned) or _HOST_ENVELOPE.starts_with_orca_header(cleaned):
            return True
    elif stripped and body_empty_or_noise:
        return True
    return is_transition_blurb(cleaned, role=norm_role)


def new_hygiene_stats() -> dict[str, Any]:
    """Create a fresh ingest hygiene receipt accumulator."""
    return {"stripped": 0, "skipped_by_reason": {}}


def ensure_hygiene_stats(stats: dict[str, Any] | None) -> dict[str, Any]:
    """Initialize an optional caller-provided receipt dict or allocate a new one."""
    if stats is None:
        return new_hygiene_stats()
    stats.setdefault("stripped", 0)
    if not isinstance(stats.get("skipped_by_reason"), dict):
        stats["skipped_by_reason"] = {}
    return stats


def record_hygiene_stats(stats: dict[str, Any] | None, result: dict[str, Any]) -> None:
    """Accumulate stripped and skipped_by_reason counters from one sanitize_for_ingest result."""
    if stats is None:
        return
    if result.get("stripped_envelopes"):
        stats["stripped"] = int(stats.get("stripped", 0)) + 1
    reason = result.get("skip_reason")
    if isinstance(reason, str) and reason:
        reasons = stats.setdefault("skipped_by_reason", {})
        reasons[reason] = int(reasons.get(reason, 0)) + 1


def merge_hygiene_stats(target: dict[str, Any], delta: dict[str, Any]) -> None:
    """Merge per-file hygiene stats into a run-level receipt dict."""
    target["stripped"] = int(target.get("stripped", 0)) + int(delta.get("stripped", 0))
    reasons = target.setdefault("skipped_by_reason", {})
    for key, val in (delta.get("skipped_by_reason") or {}).items():
        reasons[key] = int(reasons.get(key, 0)) + int(val)


def reset_hygiene_stats(stats: dict[str, Any] | None) -> None:
    """Reset a per-file hygiene accumulator before a truncated-file rescan."""
    if stats is None:
        return
    stats["stripped"] = 0
    if isinstance(stats.get("skipped_by_reason"), dict):
        stats["skipped_by_reason"].clear()
    else:
        stats["skipped_by_reason"] = {}
