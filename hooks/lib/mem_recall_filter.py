"""Pure recall envelope stripping, self-echo filtering, compact formatting, and budget fitting."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path
import re
import sys
from typing import Any, Callable, Mapping, Sequence

_HERE = Path(__file__).resolve().parent

try:
    from sulde.loader import load_module as _load_module
except ImportError:
    _load_module = None


def _load_local_dep(mod_name: str, path: Path) -> Any:
    if _load_module is not None:
        return _load_module(path, name=mod_name)
    spec = importlib.util.spec_from_file_location(mod_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load module: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(mod_name, module)
    spec.loader.exec_module(module)
    return module


_PROMPT_NOISE = _load_local_dep("_sulde_hook_prompt_noise", _HERE / "prompt_noise.py")
_SESSION_IDENTITY = _load_local_dep("_sulde_hook_session_identity", _HERE / "session_identity.py")
_INGEST_HYGIENE = _load_local_dep(
    "_sulde_hook_memory_ingest_hygiene",
    _HERE.parents[1] / "tools" / "kb-index" / "memory_ingest_hygiene.py",
)

try:
    from sulde.advisory import host_envelope as _HOST_ENVELOPE
except (ImportError, ModuleNotFoundError):
    _HOST_ENVELOPE = _load_local_dep(
        "_sulde_local_host_envelope",
        _HERE.parents[1] / "sulde" / "advisory" / "host_envelope.py",
    )

DEFAULT_PRE_INVOCATION_RECALL_MAX_CHARS = 720
MIN_PRE_INVOCATION_RECALL_CHARS = 240
COMPACT_CONTENT_CHARS = 140
TIGHT_CONTENT_CHARS = 80
MIN_FITTED_CONTENT_CHARS = 40
MAX_SHORT_PROJECT_CHARS = 24
MAX_RELATED_CHARS = 50
_MAX_ENVELOPE_SCAN_CHARS = _HOST_ENVELOPE.MAX_ENVELOPE_SCAN_CHARS
_MAX_ECHO_NORMALIZE_CHARS = 1200

_NORM_SPLIT_RE = re.compile(r"[\s`\"'“”‘’.,，。!！?？:：;；()（）\[\]【】<>《》\-—_/\\|+=*#~]+")
_ASCII_WORD_RE = re.compile(r"[a-z0-9]{2,}")
_CJK_RUN_RE = re.compile(r"[\u3400-\u9fff]+")
_LEGACY_ORCA_ITEMS_RE = re.compile(
    r"\A(?:\[[^\]]*\]\s*)*(?:─{2,}|-{4,})?[ \t]*From:[ \t]*ORCA:[A-Za-z0-9_:-]+\b",
    re.IGNORECASE,
)


DEFAULT_RECENT_WINDOW_MINUTES = 30
DEFAULT_MAX_RECENT_SAME_SESSION = 12
_CLOCK_SKEW_TOLERANCE = timedelta(minutes=2)
DEFAULT_MEM_DECAY_DAYS = 14
PROJECT_MATCH_BOOST = 1.35
CROSS_PROJECT_PENALTY = 0.75
CWD_NAME_BOOST = 1.15

_RESOLVED_INCIDENT_RE = re.compile(
    r"(?:已解决|已修复|已结案|已关闭|已合入|已归档|已完成修复|根因已定位|问题已闭环|已排查完毕|"
    r"\b(?:resolved|fixed|closed|merged|mitigated|postmortem\s+closed|issue\s+closed)\b)",
    re.IGNORECASE,
)
_DURABLE_RULE_RE = re.compile(
    r"(?:严禁|禁止|必须|永远不要|切勿|原则|约定|基线|\b(?:must\s+not|never|invariant|policy|forbidden)\b)",
    re.IGNORECASE,
)


def starts_with_orca_header(text: Any) -> bool:
    """Return True when text begins with an Orca orchestration context header."""
    return _HOST_ENVELOPE.starts_with_orca_header(text)


def strip_orchestration_envelope(prompt: Any) -> str:
    """Remove edge-anchored Orca/host system wrappers while keeping the real user prompt."""
    cleaned, _ = _INGEST_HYGIENE.strip_ingest_envelopes(prompt)
    return cleaned


def _normalize_echo_text(text: str) -> str:
    return _NORM_SPLIT_RE.sub(" ", text[:_MAX_ECHO_NORMALIZE_CHARS].lower()).strip()


def _shingles(norm_text: str) -> set[str]:
    tokens: set[str] = set(_ASCII_WORD_RE.findall(norm_text))
    for run in _CJK_RUN_RE.findall(norm_text):
        if len(run) == 1:
            tokens.add(run)
        else:
            tokens.update(run[idx : idx + 2] for idx in range(len(run) - 1))
    return tokens


def is_self_echo_candidate(prompt: str, item: Mapping[str, Any]) -> bool:
    """Detect Orca template echoes, legacy polluted rows, and verbatim/near-duplicate prompt self-echoes."""
    raw_content = str(item.get("content") or "").strip()
    if not raw_content:
        return False
    role = str(item.get("role") or "").strip().lower()
    if _PROMPT_NOISE.is_system_prompt(raw_content):
        return True
    if _INGEST_HYGIENE.is_legacy_polluted_row(raw_content, role):
        return True
    if _LEGACY_ORCA_ITEMS_RE.match(raw_content):
        return True
    if starts_with_orca_header(raw_content) or _INGEST_HYGIENE.starts_with_orca_diff(raw_content):
        cand_body = strip_orchestration_envelope(raw_content)
        if role == "user" or len(cand_body) < 20 or _PROMPT_NOISE.should_suppress_kb_monitoring_prompt(cand_body):
            return True

    q_norm = _normalize_echo_text(strip_orchestration_envelope(prompt))
    c_norm = _normalize_echo_text(strip_orchestration_envelope(raw_content))
    if not q_norm or not c_norm:
        return False
    q_shingles, c_shingles = _shingles(q_norm), _shingles(c_norm)
    if not q_shingles or not c_shingles:
        return False
    union_size = len(q_shingles | c_shingles)
    jaccard = len(q_shingles & c_shingles) / union_size if union_size else 0.0
    len_ratio = min(len(q_norm), len(c_norm)) / max(1, max(len(q_norm), len(c_norm)))
    if role == "user":
        if jaccard >= 0.72:
            return True
        overlap = len(q_shingles & c_shingles) / min(len(q_shingles), len(c_shingles))
        return len_ratio >= 0.75 and overlap >= 0.80
    return jaccard >= 0.85 and len_ratio >= 0.80


def filter_self_echo_candidates(
    prompt: str,
    candidates: Sequence[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int]:
    """Filter out self-echo / Orca template lures / legacy polluted rows before top-K selection."""
    kept: list[dict[str, Any]] = []
    seen_hashes: set[str] = set()
    dropped = 0
    for item in candidates:
        if is_self_echo_candidate(prompt, item):
            dropped += 1
            continue
        if str(item.get("role") or "").strip().lower() != "summary":
            cleaned_hash = _INGEST_HYGIENE.compute_cleaned_hash(item.get("content"))
            if cleaned_hash:
                if cleaned_hash in seen_hashes:
                    dropped += 1
                    continue
                seen_hashes.add(cleaned_hash)
        kept.append(item)
    return kept, dropped


def _parse_utc_timestamp(value: Any) -> datetime | None:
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


def _is_same_session(
    item: Mapping[str, Any],
    *,
    raw_session_id: str,
    target_sid: str,
    target_host: str,
) -> bool:
    cand_raw = str(item.get("session_id") or "").strip()
    if not cand_raw:
        return False
    cand_sid, cand_host = _SESSION_IDENTITY.normalize_session_identity(
        cand_raw, item.get("source_host") or "unknown"
    )
    if cand_sid == target_sid:
        return True
    if target_host == "unknown" and cand_host in _SESSION_IDENTITY.HOSTS:
        return _SESSION_IDENTITY.normalize_session_identity(raw_session_id, cand_host)[0] == cand_sid
    if cand_host == "unknown" and target_host in _SESSION_IDENTITY.HOSTS:
        return _SESSION_IDENTITY.normalize_session_identity(cand_raw, target_host)[0] == target_sid
    return False


def _numeric_entry_id(item: Mapping[str, Any]) -> int:
    raw_id = item.get("id")
    if isinstance(raw_id, int) and not isinstance(raw_id, bool):
        return raw_id
    return 0


def filter_same_session_recent_candidates(
    candidates: Sequence[dict[str, Any]],
    session_id: str,
    *,
    source_host: str = "unknown",
    now: datetime | None = None,
    window_minutes: int = DEFAULT_RECENT_WINDOW_MINUTES,
    max_recent: int = DEFAULT_MAX_RECENT_SAME_SESSION,
) -> tuple[list[dict[str, Any]], int]:
    """Suppress only recent same-session non-summary rows within window_minutes (capped at max_recent)."""
    items = list(candidates)
    raw_sid = str(session_id or "").strip()
    if not items or not raw_sid or window_minutes <= 0 or max_recent <= 0:
        return items, 0
    target_sid, target_host = _SESSION_IDENTITY.normalize_session_identity(raw_sid, source_host)
    if not target_sid:
        return items, 0
    now_utc = _parse_utc_timestamp(now) if now is not None else datetime.now(timezone.utc)
    if now_utc is None:
        now_utc = datetime.now(timezone.utc)
    window = timedelta(minutes=int(window_minutes))

    recent_matches: list[tuple[datetime, int, int]] = []
    for idx, item in enumerate(items):
        if str(item.get("role") or "").strip().lower() == "summary":
            continue
        if not _is_same_session(item, raw_session_id=raw_sid, target_sid=target_sid, target_host=target_host):
            continue
        cand_ts = _parse_utc_timestamp(item.get("ts"))
        if cand_ts is None:
            continue
        delta = now_utc - cand_ts
        if -_CLOCK_SKEW_TOLERANCE <= delta <= window:
            recent_matches.append((cand_ts, _numeric_entry_id(item), idx))

    if not recent_matches:
        return items, 0
    recent_matches.sort(reverse=True)
    suppressed = {idx for _, _, idx in recent_matches[: int(max_recent)]}
    kept = [item for idx, item in enumerate(items) if idx not in suppressed]
    return kept, len(suppressed)


def compute_memory_rank_multiplier(
    item: Mapping[str, Any],
    *,
    project: str = "",
    cwd: str | Path | None = None,
    now: datetime | None = None,
    stale_days: int = DEFAULT_MEM_DECAY_DAYS,
) -> float:
    """Compute pure zero-I/O project-affinity boost and stale/resolved time decay."""
    mult = 1.0
    target_proj = str(project or "").strip().lower()
    item_proj = str(item.get("project") or "").strip().lower()
    if target_proj and item_proj:
        if item_proj == target_proj:
            mult *= PROJECT_MATCH_BOOST
        else:
            mult *= CROSS_PROJECT_PENALTY
    elif cwd and item_proj:
        cwd_leaf = Path(str(cwd)).name.strip().lower()
        if cwd_leaf and cwd_leaf == item_proj:
            mult *= CWD_NAME_BOOST

    role = str(item.get("role") or "").strip().lower()
    if role == "summary":
        return round(mult, 6)

    item_ts = _parse_utc_timestamp(item.get("ts"))
    if item_ts is None or stale_days <= 0:
        return round(mult, 6)

    now_utc = _parse_utc_timestamp(now) if now is not None else datetime.now(timezone.utc)
    if now_utc is None:
        now_utc = datetime.now(timezone.utc)
    age_days = (now_utc - item_ts).total_seconds() / 86400.0
    if age_days <= float(stale_days):
        return round(mult, 6)

    content = str(item.get("content") or "")
    over_days = age_days - float(stale_days)
    is_resolved = bool(_RESOLVED_INCIDENT_RE.search(content))
    is_durable_rule = bool(_DURABLE_RULE_RE.search(content)) and not is_resolved
    if is_durable_rule:
        return round(mult, 6)
    if is_resolved:
        decay = max(0.35, 0.5 ** (over_days / 14.0))
        mult *= decay
    elif role == "user":
        decay = max(0.45, 0.65 ** (over_days / 14.0))
        mult *= decay
    elif age_days > float(stale_days * 2):
        extra_days = age_days - float(stale_days * 2)
        decay = max(0.70, 0.85 ** (extra_days / 30.0))
        mult *= decay
    return round(mult, 6)


def _short_date(ts: Any) -> str:
    raw = str(ts or "").strip()
    return raw[:10] if len(raw) >= 10 and raw[4:5] == "-" and raw[7:8] == "-" else raw[:16]


def _compact_related(related: Sequence[str]) -> str:
    cleaned = [str(entry).strip() for entry in related if isinstance(entry, str) and entry.strip()]
    if not cleaned:
        return ""
    joined = "; ".join(cleaned[:2])
    if len(joined) > MAX_RELATED_CHARS:
        joined = joined[: MAX_RELATED_CHARS - 1].rstrip() + "…"
    return f" [关联: {joined}]"


def _build_labels(item: Mapping[str, Any], *, stale_label: str | None, low_increment: bool) -> list[str]:
    labels: list[str] = []
    currentness = item.get("currentness")
    if isinstance(currentness, dict) and currentness.get("currentness"):
        labels.append(
            f"更正声明={currentness['currentness']}；"
            f"后继id={currentness.get('replacement_entry_id', '?')}；非事实核验"
        )
    provenance = item.get("source")
    if isinstance(provenance, dict) and provenance.get("truncated"):
        labels.append(f"原文截断={provenance.get('stored_chars', '?')}/{provenance.get('original_chars', '?')}")
    if low_increment:
        labels.append("低增量旁白")
    if stale_label:
        labels.append(stale_label)
    return labels


def format_recalled_item(
    item: Mapping[str, Any],
    *,
    relation: str,
    related: Sequence[str] = (),
    stale_label: str | None = None,
    low_increment: bool = False,
    content_limit: int = COMPACT_CONTENT_CHARS,
) -> str:
    """Format one recalled memory line compactly while preserving provenance markers."""
    display_content = strip_orchestration_envelope(item.get("content")) or str(item.get("content") or "")
    joined = " ".join(display_content.split())
    limit = max(MIN_FITTED_CONTENT_CHARS, int(content_limit))
    content, suffix = joined[:limit], ("…" if len(joined) > limit else "")
    origin = f"{item.get('source_host', 'unknown')}/{item.get('role', 'unknown')}"
    date_part = _short_date(item.get("ts"))
    proj_raw = str(item.get("project") or "").strip()
    proj = proj_raw[: MAX_SHORT_PROJECT_CHARS - 1] + "…" if len(proj_raw) > MAX_SHORT_PROJECT_CHARS else proj_raw
    head_parts = [f"[sulde-mem] {relation} id={item.get('id', '?')}", origin]
    if date_part:
        head_parts.append(date_part)
    if proj:
        head_parts.append(proj)
    prefix = " ".join(head_parts) + "；核对当前来源 | "
    graph_suffix = _compact_related(related)
    labels = _build_labels(item, stale_label=stale_label, low_increment=low_increment)
    if labels:
        graph_suffix += " [" + "; ".join(labels) + "]"
    return f"{prefix}{content}{suffix}{graph_suffix}"


def compute_recall_budget(
    delivery_budget: int,
    p1_texts: Sequence[str],
    *,
    cap: int = DEFAULT_PRE_INVOCATION_RECALL_MAX_CHARS,
) -> int:
    """Compute exact remaining recall character budget after P1 segments."""
    if delivery_budget <= 0 or cap <= 0:
        return 0
    valid_p1 = [text for text in p1_texts if isinstance(text, str) and text]
    p1_chars = sum(len(text) for text in valid_p1) + len(valid_p1)
    return max(0, min(int(cap), int(delivery_budget) - p1_chars))


def fit_recalled_items_to_budget(
    items: Sequence[dict[str, Any]],
    formatter: Callable[[dict[str, Any], int], str],
    *,
    max_chars: int | None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Fit formatted recall lines inside max_chars BEFORE logging to prevent ghost IDs."""
    selected = list(items)
    if not selected:
        return [], []
    if max_chars is None:
        return selected, [formatter(item, COMPACT_CONTENT_CHARS) for item in selected]
    budget = int(max_chars)
    if budget <= 0:
        return [], []

    lines = [formatter(item, COMPACT_CONTENT_CHARS) for item in selected]
    if len("\n".join(lines)) <= budget:
        return selected, lines

    if len(selected) >= 2:
        pair = selected[:2]
        excess = len("\n".join(lines[:2])) - budget
        candidate_limit = max(TIGHT_CONTENT_CHARS, COMPACT_CONTENT_CHARS - (excess + 1) // 2)
        for limit in dict.fromkeys((candidate_limit, TIGHT_CONTENT_CHARS)):
            pair_lines = [formatter(item, limit) for item in pair]
            if len("\n".join(pair_lines)) <= budget:
                return pair, pair_lines

    first, first_line = selected[0], lines[0]
    if len(first_line) <= budget:
        return [first], [first_line]
    reduced = COMPACT_CONTENT_CHARS - (len(first_line) - budget)
    if reduced >= MIN_FITTED_CONTENT_CHARS:
        fitted = formatter(first, reduced)
        if len(fitted) <= budget:
            return [first], [fitted]
    return [], []
