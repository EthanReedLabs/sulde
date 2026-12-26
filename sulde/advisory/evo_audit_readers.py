"""Strictly read-only bounded telemetry readers for ``sulde-evo-audit-v1``.

Zero filesystem writes, zero locks, zero temp files, zero subprocesses.
Hard 2 MiB EOF tail seek on JSONL logs and ``?mode=ro&immutable=1`` SQLite URI.
"""

from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
from typing import Any, Mapping

from sulde.advisory.hygiene_metrics import ADOPTION_SCHEMA, summarize_adoption

MAX_TAIL_BYTES = 2 * 1024 * 1024
MAX_STATUSLINE_BYTES = 64 * 1024
MAX_DISTILL_BYTES = 2 * 1024 * 1024
SENSITIVE_DROP_KEYS: frozenset[str] = frozenset({
    "cwd", "query_head", "prompt", "user_prompt", "raw_text", "raw_prompt",
})
VALID_HOOK_OK_ERRORS: frozenset[str | None] = frozenset({None, "", "normal"})
STATUSLINE_STALE_SECONDS = 3600
_SCHEDULER_DISABLED_MARKERS: frozenset[str] = frozenset({
    "scheduler_probe:windows_task_disabled",
    "scheduler_probe:launchd_disabled",
    "scheduler_probe:systemd_disabled",
    "scheduler_disabled",
})
_SCHEDULER_BENIGN_ALLOWLIST: frozenset[str] = frozenset({
    "scheduler_process_ready",
})

_WIN_USER_PATH_RE = re.compile(r"[A-Za-z]:[\\/]Users[\\/][^\\/\s\"'`]+(?:[\\/][^\s\"'`,;)]*)?", re.IGNORECASE)
_POSIX_HOME_PATH_RE = re.compile(r"(?:/Users/|/home/)[^/\s\"'`]+(?:/[^\s\"'`,;)]*)?")
_WIN_DRIVE_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s\"'`,;)]+")
_CARD_FIELD_RE = re.compile(r"^-\s*\*\*([^*]+)\*\*[：:]\s*(.*)$")
_SLUG_RE = re.compile(r"[^a-z0-9_\u4e00-\u9fff-]+")
_BARE_ENTRY_ID_RE = re.compile(r"\b(\d{1,10})\b")
_TAGGED_ENTRY_ID_RE = re.compile(
    r"(?i)(?:\b(?:entry[_\s-]?id|memory[_\s-]?entry(?:\s+id)?|mem[_\s-]?id)\s*[:=#]\s*|(?<![a-z0-9_])id=)(\d{1,10})\b"
)
_HEADING_BRACKET_TAG_RE = re.compile(r"^\[([^\[\]\r\n]{1,48})\]")
_HEADING_COLON_TAG_RE = re.compile(r"^([A-Za-z0-9_.-]{2,48})\s*[:：]\s*Layer1\b", re.IGNORECASE)
_HEADING_PAREN_TAG_RE = re.compile(r"Layer1[^()\r\n]{0,32}\(([^()\r\n]{1,48})\)", re.IGNORECASE)
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SULDE_TOKEN_RE = re.compile(r"\bSulde\b", re.IGNORECASE)
_IGNORED_PROJECTS = frozenset({"", "unknown", "default"})


def redact_text(value: str) -> str:
    """Remove raw OS user-home and absolute drive paths from free text."""
    if not isinstance(value, str) or not value:
        return ""
    home_str = str(Path.home())
    text = value.replace(home_str, "<HOME>").replace(home_str.replace("\\", "/"), "<HOME>") if home_str else value
    text = _WIN_USER_PATH_RE.sub("<HOME>/<REDACTED>", text)
    text = _POSIX_HOME_PATH_RE.sub("<HOME>/<REDACTED>", text)
    return _WIN_DRIVE_PATH_RE.sub("<PATH_REDACTED>", text)


def redact_data_dir(data_dir: Path) -> str:
    """Return a path-safe redacted label for the audited telemetry root."""
    default_kb = (Path.home() / ".sulde" / "data" / "kb").resolve(strict=False)
    if data_dir.expanduser().resolve(strict=False) == default_kb:
        return "<HOME>/.sulde/data/kb"
    return "<CUSTOM_DATA_DIR>"


def parse_iso_utc(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp string into a UTC-aware datetime."""
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def parse_row_timestamp(row: dict[str, Any]) -> datetime | None:
    """Extract a UTC-aware timestamp from standard Sulde telemetry row keys."""
    for key in ("ts", "at", "recall_ts", "generated_at"):
        dt = parse_iso_utc(row.get(key))
        if dt is not None:
            return dt
    time_ns = row.get("time_ns")
    if type(time_ns) is int and time_ns > 0:
        try:
            return datetime.fromtimestamp(time_ns / 1_000_000_000, tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    return None


def _in_window(ts: datetime | None, start: datetime, end: datetime) -> bool:
    return ts is not None and start <= ts <= end


def _jsonl_result(
    status: str,
    *,
    file_bytes: int = 0,
    tail_bytes: int = 0,
    truncated: bool = False,
    rows: list[dict[str, Any]] | None = None,
    total_parsed: int = 0,
    parse_errors: int = 0,
    error_reason: str | None = None,
) -> dict[str, Any]:
    row_list = rows or []
    res: dict[str, Any] = {
        "status": status,
        "file_bytes": file_bytes,
        "tail_bytes_read": tail_bytes,
        "truncated_to_tail": truncated,
        "rows": row_list,
        "total_parsed": total_parsed,
        "records_in_window": len(row_list),
        "parse_errors": parse_errors,
    }
    if error_reason:
        res["error_reason"] = error_reason
    return res


def read_jsonl_tail(
    path: Path,
    window_start: datetime,
    window_end: datetime,
    *,
    max_bytes: int = MAX_TAIL_BYTES,
) -> dict[str, Any]:
    """Read up to ``max_bytes`` from EOF of a JSONL file without mutating disk."""
    if not path.is_file():
        return _jsonl_result("missing")
    try:
        file_bytes = path.stat().st_size
        if file_bytes == 0:
            return _jsonl_result("empty")
        truncated = file_bytes > max_bytes
        with path.open("rb") as fh:
            if truncated:
                fh.seek(file_bytes - max_bytes)
                fh.readline()
            raw = fh.read(max_bytes)
    except OSError as exc:
        return _jsonl_result("error", parse_errors=1, error_reason=type(exc).__name__)

    rows: list[dict[str, Any]] = []
    total_parsed = 0
    parse_errors = 0
    for line in raw.decode("utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except ValueError:
            parse_errors += 1
            continue
        if not isinstance(obj, dict):
            parse_errors += 1
            continue
        total_parsed += 1
        ts = parse_row_timestamp(obj)
        if _in_window(ts, window_start, window_end):
            clean = {k: v for k, v in obj.items() if k not in SENSITIVE_DROP_KEYS}
            clean["_ts_utc"] = ts
            rows.append(clean)
    return _jsonl_result(
        "ok" if rows else "empty",
        file_bytes=file_bytes,
        tail_bytes=len(raw),
        truncated=truncated,
        rows=rows,
        total_parsed=total_parsed,
        parse_errors=parse_errors,
    )


def _summarize_hygiene_tail_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Bounded dict-schema fallback when hygiene-adoption.jsonl exceeds 2 MiB."""
    emitted_by_kind: dict[str, int] = {}
    remediated_by_kind: dict[str, int] = {}
    followed_by_kind: dict[str, int] = {}
    first_emitted: dict[tuple[str, str, str], tuple[int, str, int]] = {}
    complete_obs: dict[tuple[str, str], list[tuple[int, dict[str, int]]]] = {}
    for idx, row in enumerate(rows):
        if row.get("schema") != ADOPTION_SCHEMA:
            continue
        sess, fhash = str(row.get("session_sha256") or ""), str(row.get("file_sha256") or "")
        if row.get("event") == "hygiene_hint_emitted":
            for item in row.get("emitted") or ():
                if isinstance(item, dict) and isinstance(item.get("kind"), str) and isinstance(item.get("key_sha256"), str) and type(item.get("metric", 1)) is int:
                    kind, khash, metric = item["kind"], item["key_sha256"], item.get("metric", 1)
                    emitted_by_kind[kind] = emitted_by_kind.get(kind, 0) + 1
                    if sess and fhash:
                        first_emitted.setdefault((sess, fhash, khash), (idx, kind, metric))
        if row.get("complete_active") is True and sess and fhash:
            active_map = {it["key_sha256"]: it["metric"] for it in (row.get("active") or ()) if isinstance(it, dict) and isinstance(it.get("key_sha256"), str) and type(it.get("metric")) is int}
            complete_obs.setdefault((sess, fhash), []).append((idx, active_map))

    for (sess, fhash, khash), (first_idx, kind, metric) in first_emitted.items():
        later = [obs for obs in complete_obs.get((sess, fhash), ()) if obs[0] > first_idx]
        if not later:
            continue
        followed_by_kind[kind] = followed_by_kind.get(kind, 0) + 1
        if later[-1][1].get(khash, 0) <= metric:
            remediated_by_kind[kind] = remediated_by_kind.get(kind, 0) + 1

    same_session = {
        k: {"followed_up": followed_by_kind.get(k, 0), "remediated": remediated_by_kind.get(k, 0), "rate": round(remediated_by_kind.get(k, 0) / followed_by_kind[k], 4) if followed_by_kind.get(k, 0) else None}
        for k in sorted(emitted_by_kind)
    }
    return {"hygiene_hint_emitted": {"total": sum(emitted_by_kind.values()), "by_kind": emitted_by_kind}, "same_session_by_kind": same_session}


def read_hygiene_adoption(data_dir: Path, window_start: datetime, window_end: datetime) -> dict[str, Any]:
    """Read advisory/hygiene-adoption.jsonl via summarize_adoption or 2 MiB tail."""
    path = data_dir / "advisory" / "hygiene-adoption.jsonl"
    if not path.is_file():
        return {"status": "missing", "file_bytes": 0, "tail_bytes_read": 0, "truncated_to_tail": False, "records_in_window": 0, "parse_errors": 0, "summary": {}}
    try:
        file_bytes = path.stat().st_size
    except OSError as exc:
        return {"status": "error", "error_reason": type(exc).__name__, "file_bytes": 0, "tail_bytes_read": 0, "truncated_to_tail": False, "records_in_window": 0, "parse_errors": 1, "summary": {}}
    if file_bytes == 0:
        return {"status": "empty", "file_bytes": 0, "tail_bytes_read": 0, "truncated_to_tail": False, "records_in_window": 0, "parse_errors": 0, "summary": {}}
    if file_bytes <= MAX_TAIL_BYTES:
        summary = summarize_adoption(data_dir, since_ns=int(window_start.timestamp() * 1_000_000_000))
        records = int(summary.get("records_read") or 0)
        return {"status": "ok" if records > 0 else "empty", "file_bytes": file_bytes, "tail_bytes_read": file_bytes, "truncated_to_tail": False, "records_in_window": records, "parse_errors": int(summary.get("corrupt_lines") or 0), "summary": summary}
    tail = read_jsonl_tail(path, window_start, window_end)
    return {**{k: tail[k] for k in ("status", "file_bytes", "tail_bytes_read", "truncated_to_tail", "records_in_window", "parse_errors")}, "summary": _summarize_hygiene_tail_rows(tail["rows"])}


def read_hook_observer_sqlite(path: Path, window_start: datetime, window_end: datetime) -> dict[str, Any]:
    """Read hook-observer/observations.sqlite3 via immutable read-only URI."""
    if not path.is_file():
        return {"status": "missing", "file_bytes": 0, "total_rows": 0, "records_in_window": 0, "durations_ms": [], "timed_durations": [], "violation_timestamps": [], "error_count": 0, "contract_violations": 0, "parse_errors": 0}
    try:
        file_bytes = path.stat().st_size
        uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
        with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
            raw_rows = conn.execute("SELECT at, row FROM observations").fetchall()
    except (OSError, sqlite3.Error) as exc:
        return {"status": "error", "error_reason": type(exc).__name__, "file_bytes": 0, "total_rows": 0, "records_in_window": 0, "durations_ms": [], "timed_durations": [], "violation_timestamps": [], "error_count": 0, "contract_violations": 0, "parse_errors": 1}

    durations: list[float] = []
    timed_durations: list[tuple[datetime, float]] = []
    violation_timestamps: list[datetime] = []
    error_count = contract_violations = parse_errors = in_window = 0
    for at_col, row_json in raw_rows:
        try:
            obj = json.loads(row_json) if isinstance(row_json, str) else None
        except ValueError:
            parse_errors += 1
            continue
        if not isinstance(obj, dict):
            parse_errors += 1
            continue
        ts = parse_iso_utc(obj.get("at") or at_col)
        if not _in_window(ts, window_start, window_end) or ts is None:
            continue
        in_window += 1
        if obj.get("schema") != "hook-observer-v1":
            contract_violations += 1
            violation_timestamps.append(ts)
        if obj.get("error_category") not in VALID_HOOK_OK_ERRORS:
            error_count += 1
            contract_violations += 1
            violation_timestamps.append(ts)
        dur = obj.get("duration_ms")
        if isinstance(dur, (int, float)) and not isinstance(dur, bool) and dur >= 0:
            dur_f = float(dur)
            durations.append(dur_f)
            timed_durations.append((ts, dur_f))
    return {"status": "ok" if in_window > 0 else "empty", "file_bytes": file_bytes, "total_rows": len(raw_rows), "records_in_window": in_window, "durations_ms": durations, "timed_durations": timed_durations, "violation_timestamps": violation_timestamps, "error_count": error_count, "contract_violations": contract_violations, "parse_errors": parse_errors}


def _classify_statusline_state(obj: dict[str, Any], healthy: bool | None) -> tuple[str, list[str]]:
    if healthy is True:
        return "healthy", []
    if healthy is not False:
        return "unhealthy", []
    life = obj.get("life")
    if (
        obj.get("scope") != "background_runtime"
        or not isinstance(life, dict)
        or life.get("global_status") != "unknown"
        or life.get("background_status") != "unknown"
        or life.get("interactive_status") != "unobserved"
        or life.get("background_reasons") != ["life_state_missing"]
    ):
        return "unhealthy", []
    sr = life.get("source_reasons")
    if not isinstance(sr, dict):
        return "unhealthy", []
    combined: list[str] = []
    for key in ("scheduler", "operational"):
        raw = sr.get(key)
        if raw is not None:
            if not isinstance(raw, list) or any(not isinstance(item, str) for item in raw):
                return "unhealthy", []
            combined.extend(raw)
    if not combined:
        return "unhealthy", []
    allowed = _SCHEDULER_DISABLED_MARKERS | _SCHEDULER_BENIGN_ALLOWLIST
    if not all(item in allowed for item in combined):
        return "unhealthy", []
    disabled = sorted({item for item in combined if item in _SCHEDULER_DISABLED_MARKERS})
    if not disabled:
        return "unhealthy", []
    return "wrapped_idle", ["life_state_missing", *disabled]


def read_statusline_projection(path: Path, *, now_utc: datetime | None = None) -> dict[str, Any]:
    """Read projections/sulde-statusline-v1.json directly (never shell out)."""
    base_extra = {
        "generated_at": None, "scope": "", "publisher_generation": None,
        "snapshot_age_seconds": None, "stale": False, "statusline_idle_reasons": [],
    }
    if not path.is_file():
        return {"status": "missing", "file_bytes": 0, "healthy": None, "status_latency_ms": None, "statusline_state": "missing", "parse_errors": 0, **base_extra}
    try:
        file_bytes = path.stat().st_size
        with path.open("rb") as fh:
            obj = json.loads(fh.read(MAX_STATUSLINE_BYTES).decode("utf-8", errors="replace"))
    except (OSError, ValueError) as exc:
        return {"status": "error", "error_reason": type(exc).__name__, "file_bytes": 0, "healthy": None, "status_latency_ms": None, "statusline_state": "unhealthy", "parse_errors": 1, **base_extra}
    if not isinstance(obj, dict):
        return {"status": "error", "error_reason": "non_dict_json", "file_bytes": file_bytes, "healthy": None, "status_latency_ms": None, "statusline_state": "unhealthy", "parse_errors": 1, **base_extra}
    raw_lat = obj.get("status_latency_ms", obj.get("duration_ms"))
    latency = float(raw_lat) if isinstance(raw_lat, (int, float)) and not isinstance(raw_lat, bool) else None
    healthy = obj.get("healthy") if isinstance(obj.get("healthy"), bool) else None
    gen_raw = obj.get("generated_at")
    generated_at = gen_raw if isinstance(gen_raw, str) and gen_raw.strip() else None
    gen_dt = parse_iso_utc(generated_at) if generated_at else None
    ref_now = now_utc if now_utc is not None else datetime.now(timezone.utc)
    age_sec = round(max(0.0, (ref_now - gen_dt).total_seconds()), 2) if gen_dt is not None else None
    state, idle_reasons = _classify_statusline_state(obj, healthy)
    return {
        "status": "ok", "file_bytes": file_bytes, "truncated_to_cap": file_bytes > MAX_STATUSLINE_BYTES,
        "schema": str(obj.get("schema") or ""), "healthy": healthy, "status_latency_ms": latency,
        "generated_at": generated_at, "scope": str(obj.get("scope") or ""),
        "publisher_generation": obj.get("publisher_generation"),
        "snapshot_age_seconds": age_sec, "stale": bool(age_sec is not None and age_sec > STATUSLINE_STALE_SECONDS),
        "statusline_state": state, "statusline_idle_reasons": idle_reasons, "parse_errors": 0,
    }


def _sanitize_tag(raw: str) -> str:
    return _SLUG_RE.sub("-", redact_text(raw).strip().lower()).strip("-")[:48]


def _lookup_entry_projects_ro(db_path: Path, entry_ids: set[int]) -> dict[int, str]:
    """Read entry_id -> project from memory.db strictly via ?mode=ro&immutable=1."""
    if not entry_ids or db_path.is_symlink() or not db_path.is_file():
        return {}
    batch = sorted(entry_ids)[:500]
    placeholders = ",".join("?" for _ in batch)
    try:
        uri = db_path.resolve().as_uri() + "?mode=ro&immutable=1"
        with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
            rows = conn.execute(
                f"SELECT id, project FROM mem_entries WHERE id IN ({placeholders})", batch
            ).fetchall()
    except (OSError, sqlite3.Error):
        return {}
    return {
        int(row_id): proj.strip()
        for row_id, proj in rows
        if isinstance(proj, str) and proj.strip().lower() not in _IGNORED_PROJECTS
    }


def _extract_card_entry_ids(fields: Mapping[str, str]) -> list[int]:
    """Extract bare IDs only from dedicated entry_id keys; tagged-only from free-text evidence."""
    ids: list[int] = []
    for key in ("一手证据 entry_id", "entry_id"):
        raw = fields.get(key)
        if raw:
            ids.extend(int(m) for m in _BARE_ENTRY_ID_RE.findall(raw))
    for key in ("一手证据", "evidence"):
        raw = fields.get(key)
        if raw:
            ids.extend(int(m) for m in _TAGGED_ENTRY_ID_RE.findall(raw))
    return ids


def _resolve_card_project_tag(heading: str, fields: Mapping[str, str], id_to_project: Mapping[int, str]) -> str:
    for key in ("项目", "project", "项目标识", "project_id", "来源项目", "source_project"):
        raw = (fields.get(key) or "").strip()
        if raw and raw.lower() not in _IGNORED_PROJECTS and (tag := _sanitize_tag(raw)):
            return tag
    head = heading.strip()
    for regex in (_HEADING_BRACKET_TAG_RE, _HEADING_COLON_TAG_RE, _HEADING_PAREN_TAG_RE):
        m = regex.search(head)
        if m and not _DATE_ONLY_RE.fullmatch(m.group(1).strip()):
            cand = _sanitize_tag(m.group(1))
            if cand and cand not in _IGNORED_PROJECTS:
                return cand
    resolved = [
        tag
        for eid in _extract_card_entry_ids(fields)
        if (proj := id_to_project.get(eid)) and (tag := _sanitize_tag(proj)) and tag not in _IGNORED_PROJECTS
    ]
    if resolved:
        counts: dict[str, int] = {}
        for tag in resolved:
            counts[tag] = counts.get(tag, 0) + 1
        return max(counts, key=counts.__getitem__)
    for key in ("任务与触发场景", "任务目标", "触发场景"):
        val = (fields.get(key) or "").strip()
        if not val:
            continue
        m = _HEADING_BRACKET_TAG_RE.match(val)
        if m and (tag := _sanitize_tag(m.group(1))) and tag not in _IGNORED_PROJECTS:
            return tag
        if _SULDE_TOKEN_RE.search(val):
            return "sulde"
    return ""


def _build_card(heading: str, fields: Mapping[str, str], id_to_project: Mapping[int, str]) -> dict[str, Any]:
    raw_ev = (fields.get("证据状态") or fields.get("evidence_status") or "").strip().lower()
    ev_status = "verified" if raw_ev.startswith(("verified", "已实证")) else ("inconclusive" if raw_ev.startswith("inconclusive") else "unverified")
    core = redact_text(fields.get("沉淀候选") or fields.get("可跨项目复用的内核") or "")
    return {
        "evidence_status": ev_status,
        "problem_class": _sanitize_tag(fields.get("问题类型") or fields.get("problem_class") or "general") or "general",
        "project_tag": _resolve_card_project_tag(heading, fields, id_to_project),
        "has_reusable_core": bool(core.strip()),
    }


def _parse_single_card(section: str, id_to_project: Mapping[int, str] | None = None) -> dict[str, Any] | None:
    lines = section.splitlines()
    heading = lines[0].strip() if lines else ""
    fields = {m.group(1).strip(): m.group(2).strip() for ln in lines[1:] if (m := _CARD_FIELD_RE.match(ln.strip()))}
    return _build_card(heading, fields, id_to_project or {}) if fields else None


def read_distill_candidates(path: Path) -> dict[str, Any]:
    """Parse Layer1 problem cards from distill-candidates.md with path redaction."""
    if not path.is_file():
        return {"status": "missing", "file_bytes": 0, "total_cards": 0, "verified_cards": 0, "inconclusive_cards": 0, "cards": [], "parse_errors": 0}
    try:
        file_bytes = path.stat().st_size
        with path.open("rb") as fh:
            text = fh.read(MAX_DISTILL_BYTES).decode("utf-8", errors="replace")
    except OSError as exc:
        return {"status": "error", "error_reason": type(exc).__name__, "file_bytes": 0, "total_cards": 0, "verified_cards": 0, "inconclusive_cards": 0, "cards": [], "parse_errors": 1}
    parsed_sections: list[tuple[str, dict[str, str]]] = []
    lookup_ids: set[int] = set()
    for sec in re.split(r"(?m)^###\s+", text)[1:]:
        lines = sec.splitlines()
        fields = {m.group(1).strip(): m.group(2).strip() for ln in lines[1:] if (m := _CARD_FIELD_RE.match(ln.strip()))}
        if not fields:
            continue
        parsed_sections.append((lines[0].strip() if lines else "", fields))
        lookup_ids.update(_extract_card_entry_ids(fields))
    id_to_project = _lookup_entry_projects_ro(path.parent / "memory.db", lookup_ids)
    cards = [_build_card(heading, fields, id_to_project) for heading, fields in parsed_sections]
    verified = sum(1 for c in cards if c["evidence_status"] == "verified")
    inconclusive = sum(1 for c in cards if c["evidence_status"] == "inconclusive")
    return {"status": "ok" if cards else "empty", "file_bytes": file_bytes, "truncated_to_cap": file_bytes > MAX_DISTILL_BYTES, "total_cards": len(cards), "verified_cards": verified, "inconclusive_cards": inconclusive, "cards": cards, "parse_errors": 0}


def read_all_telemetry_sources(data_dir: Path, window_start: datetime, window_end: datetime) -> dict[str, dict[str, Any]]:
    """Collect all 10 bounded read-only telemetry sources under ``data_dir``."""
    return {
        "recall_log": read_jsonl_tail(data_dir / "recall-log.jsonl", window_start, window_end),
        "mem_adoption_log": read_jsonl_tail(data_dir / "mem-adoption-log.jsonl", window_start, window_end),
        "mem_adoption_health": read_jsonl_tail(data_dir / "mem-adoption-health.jsonl", window_start, window_end),
        "advisory_observations": read_jsonl_tail(data_dir / "advisory" / "observations.jsonl", window_start, window_end),
        "hygiene_adoption": read_hygiene_adoption(data_dir, window_start, window_end),
        "agent_security_telemetry": read_jsonl_tail(data_dir / "advisory" / "agent-security-telemetry.jsonl", window_start, window_end),
        "host_capabilities": read_jsonl_tail(data_dir / "host-capabilities.jsonl", window_start, window_end),
        "hook_observer": read_hook_observer_sqlite(data_dir / "hook-observer" / "observations.sqlite3", window_start, window_end),
        "statusline_projection": read_statusline_projection(data_dir / "projections" / "sulde-statusline-v1.json", now_utc=window_end),
        "distill_candidates": read_distill_candidates(data_dir / "distill-candidates.md"),
    }
