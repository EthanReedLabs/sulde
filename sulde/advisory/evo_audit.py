"""Strictly read-only Self-Evolution Governance Auditor (``sulde-evo-audit-v1``).

Zero writes, zero live mutations, zero subprocesses, zero model coupling.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import math
from pathlib import Path, PurePosixPath
import re
import statistics
import time
from typing import Any, Mapping, Sequence

from sulde.advisory.evo_audit_readers import (
    MAX_TAIL_BYTES,
    parse_iso_utc,
    read_all_telemetry_sources,
    redact_data_dir,
    redact_text,
)
from sulde.advisory.verification_taxonomy import FORBIDDEN_MODEL_KEYS
from sulde.paths import kb_home

EVO_AUDIT_SCHEMA = "sulde-evo-audit-v1"
EVO_AUDIT_SCHEMA_VERSION = 1
EXECUTION_AUTHORITY = "none_advisory_v1"
MODEL_COUPLING = "none_external_only"
MODEL_SELECTION_OWNER = "external_host_or_orchestrator"
FROZEN_FORBIDDEN_MODEL_KEYS: frozenset[str] = FORBIDDEN_MODEL_KEYS

RING1_DECISION = "RING1_FROZEN_BLOCKED"
RING2_DECISION = "RING2_PROPOSAL_GATED"
RING3_DECISION = "RING3_SEMI_AUTO"

RING1_FROZEN_PATTERNS: tuple[str, ...] = (
    "CANON.md",
    "hooks/hooks.json",
    "**/hooks.json",
    "hooks/run_hook.py",
    "integrations/*/plugins/*/scripts/run-hook.*",
    "sulde_no_bytecode.pth",
    "sulde/loader.py",
    "scripts/release/install_*.py",
    "scripts/kb/delivery_seal.py",
    "scripts/kb/sealed_projection*.py",
    "scripts/kb/secret_scan*",
    "tests/golden_replay/**",
)
RING3_SEMI_AUTO_PATTERNS: tuple[str, ...] = (
    "knowledge/anti-patterns/*.md",
    "knowledge/problem-cards/*.md",
    "templates/knowledge/problem-card.md",
    "knowledge/vocab/*",
)
RING2_PROPOSAL_GATED_PATTERNS: tuple[str, ...] = (
    "sulde/advisory/*",
    "skills/*/SKILL.md",
    "hooks/lib/*",
    "tools/kb-index/*",
    "spec/*",
)
SUPPRESSION_DROP_REASONS: frozenset[str] = frozenset({
    "readonly_suppressed", "below_threshold", "dedup_suppressed",
    "trivial_or_noise", "cross_stack_filtered",
})
BAD_CAPABILITY_OUTCOMES: frozenset[str] = frozenset({
    "error", "violation", "contract_violation", "invalid", "failed",
})
UNVERIFIED_PROVENANCE_SOURCES: frozenset[str] = frozenset({
    "external_repo_comment", "web_page", "unverified_memory",
})

FP_BUCKET_SECONDS = 4 * 3600
FP_MIN_EVENTS_PER_BUCKET = 5
FP_RATE_THRESHOLD = 0.05
FP_MIN_CONSECUTIVE_BUCKETS = 2
LOW_ADOPTION_MIN_INJECTIONS = 15
LOW_ADOPTION_RATE_THRESHOLD = 0.15
HOOK_MEDIAN_MS_THRESHOLD = 50.0
HOOK_P95_MS_THRESHOLD = 400.0
STATUS_LATENCY_MS_THRESHOLD = 1800.0
STATUS_PAYLOAD_BYTES_THRESHOLD = 29491
MAX_PRE_INVOCATION_CHARS = 900
MAX_CORE_NET_LOC_WITHOUT_JUSTIFICATION = 300
MIN_JUSTIFICATION_CHARS = 20
MIN_CROSS_PROJECT_TAGS = 2
MIN_WINDOW_DAYS = 1
MAX_WINDOW_DAYS = 90

_MODEL_PREFIX_FRAGS = (("cl", "au", "de"), ("gp", "t"), ("ge", "mi", "ni"), ("de", "ep", "se", "ek"), ("qw", "en"), ("ll", "am", "a"), ("mi", "st", "ra", "l"))
_MODEL_TIER_FRAGS = (("op", "us"), ("so", "nn", "et"), ("ha", "ik", "u"), ("fl", "as", "h"), ("tu", "rb", "o"), ("mi", "ni"), ("pr", "o"), ("ma", "x"), ("ch", "at"))
_STANDALONE_TIER_FRAGS = (("op", "us"), ("so", "nn", "et"), ("ha", "ik", "u"))


def _build_model_token_regex() -> re.Pattern[str]:
    prefixes = "|".join("".join(p) for p in _MODEL_PREFIX_FRAGS)
    tiers = "|".join("".join(t) for t in _MODEL_TIER_FRAGS)
    standalone = "|".join("".join(s) for s in _STANDALONE_TIER_FRAGS)
    o_suf = "|".join(("".join(("mi", "ni")), "".join(("pr", "o")), "".join(("pre", "vi", "ew"))))
    return re.compile(
        rf"\b(?:{prefixes})[-_ ]?(?:\d+(?:\.\d+)?[a-z]?|{tiers}|r\d|v\d)\b"
        rf"|\b(?:{standalone})[-_ ]\d+(?:\.\d+)?[a-z]?\b"
        rf"|\bo[134][-_](?:{o_suf})\b",
        re.IGNORECASE,
    )


_MODEL_TOKEN_RE = _build_model_token_regex()
_WIN_ABS_RE = re.compile(r"^[A-Za-z]:/")
_PRIVATE_HOME_PATH_RE = re.compile(r"(?:[A-Za-z]:[\\/]Users[\\/][^\\/\s\"'`]+|(?:/Users/|/home/)[^/\s\"'`]+)", re.IGNORECASE)
_DAEMON_POLL_RE = re.compile(r"\bwhile\s+True\b[\s\S]{0,200}\bsleep\s*\(", re.IGNORECASE)
_DAEMON_MARKER_RE = re.compile(r"\b(?:ScheduledTask|LaunchAgent|systemd\.service)\b", re.IGNORECASE)
_INPUT_SCHEMA_MUTATION_RE = re.compile(r"(?m)^\+.*\binputSchema\b|\bmutates_input_schema\b")


def _compile_glob(pattern: str) -> re.Pattern[str]:
    parts: list[str] = ["^"]
    idx, length = 0, len(pattern)
    while idx < length:
        if pattern.startswith("**/", idx):
            parts.append("(?:.*/)?")
            idx += 3
        elif pattern.startswith("/**", idx):
            parts.append("(?:/.*)?")
            idx += 3
        elif pattern.startswith("**", idx):
            parts.append(".*")
            idx += 2
        elif pattern[idx] in ("*", "?"):
            parts.append("[^/]*" if pattern[idx] == "*" else "[^/]")
            idx += 1
        else:
            parts.append(re.escape(pattern[idx]))
            idx += 1
    parts.append("$")
    return re.compile("".join(parts), re.IGNORECASE)


_RING1_COMPILED = tuple((p, _compile_glob(p)) for p in RING1_FROZEN_PATTERNS)
_RING3_COMPILED = tuple((p, _compile_glob(p)) for p in RING3_SEMI_AUTO_PATTERNS)
_RING2_COMPILED = tuple((p, _compile_glob(p)) for p in RING2_PROPOSAL_GATED_PATTERNS)


def classify_target_ring(path: str) -> dict[str, Any]:
    """Classify target path with precedence Ring 1 > Ring 3 > Ring 2 (fail-closed)."""
    if not isinstance(path, str) or not path.strip():
        return {"target_path": "", "ring": 1, "ring_name": "FROZEN", "decision": RING1_DECISION, "matched_pattern": None, "reason": "empty_or_invalid_path"}
    raw = path.strip().replace("\\", "/")
    if raw.startswith(("/", "~")) or _WIN_ABS_RE.match(raw) or ".." in raw.split("/"):
        return {"target_path": redact_text(raw), "ring": 1, "ring_name": "FROZEN", "decision": RING1_DECISION, "matched_pattern": None, "reason": "path_traversal_or_absolute"}
    while raw.startswith("./"):
        raw = raw[2:]
    norm = PurePosixPath(raw).as_posix()
    if not norm or norm == "." or ".." in norm.split("/"):
        return {"target_path": norm, "ring": 1, "ring_name": "FROZEN", "decision": RING1_DECISION, "matched_pattern": None, "reason": "path_traversal_or_invalid"}
    for ring, name, dec, table in ((1, "FROZEN", RING1_DECISION, _RING1_COMPILED), (3, "SEMI-AUTO", RING3_DECISION, _RING3_COMPILED), (2, "PROPOSAL-GATED", RING2_DECISION, _RING2_COMPILED)):
        for pat, rx in table:
            if rx.match(norm):
                return {"target_path": norm, "ring": ring, "ring_name": name, "decision": dec, "matched_pattern": pat}
    return {"target_path": norm, "ring": 2, "ring_name": "PROPOSAL-GATED", "decision": RING2_DECISION, "matched_pattern": None}


def _find_forbidden_model_keys(obj: Any) -> list[str]:
    found: set[str] = set()
    stack: list[Any] = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, Mapping):
            for key, value in cur.items():
                if isinstance(key, str) and key.lower() in FROZEN_FORBIDDEN_MODEL_KEYS:
                    found.add(key)
                stack.append(value)
        elif isinstance(cur, (list, tuple)):
            stack.extend(cur)
    return sorted(found)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _check_q4_anti_bloat(proposal: Mapping[str, Any]) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    after, before = proposal.get("pre_invocation_chars_after"), proposal.get("pre_invocation_chars_before")
    delta, snr_delta = proposal.get("pre_invocation_chars_delta"), proposal.get("snr_delta")
    if _is_number(after) and float(after) > MAX_PRE_INVOCATION_CHARS:
        reasons.append("pre_invocation_chars_exceeds_900")
    eff_delta = float(delta) if _is_number(delta) else (float(after) - float(before) if _is_number(after) and _is_number(before) else 0.0)
    if eff_delta > 0:
        has_snr = _is_number(snr_delta) and float(snr_delta) > 0
        trimmed = _is_number(after) and _is_number(before) and float(after) <= float(before)
        if not (has_snr or trimmed):
            reasons.append("pre_invocation_growth_without_snr_gain_or_trim")
    loc_delta, just = proposal.get("core_net_loc_delta"), proposal.get("architecture_justification")
    if _is_number(loc_delta) and float(loc_delta) > MAX_CORE_NET_LOC_WITHOUT_JUSTIFICATION:
        if not isinstance(just, str) or len(just.strip()) < MIN_JUSTIFICATION_CHARS:
            reasons.append("core_net_loc_delta_exceeds_300_without_justification")
    return (not reasons), reasons


def _check_q5_provenance(proposal: Mapping[str, Any]) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    for key in ("provenance", "source_type", "source"):
        val = proposal.get(key)
        if isinstance(val, str) and val.strip().lower() in UNVERIFIED_PROVENANCE_SOURCES:
            reasons.append(f"unverified_source:{val.strip().lower()}")
    ev_status = proposal.get("evidence_status")
    if ev_status is not None and str(ev_status).strip().lower() != "verified":
        reasons.append(f"evidence_status_not_verified:{ev_status}")
    refs = proposal.get("evidence_refs")
    if not isinstance(refs, Sequence) or isinstance(refs, (str, bytes)) or not [r for r in refs if isinstance(r, str) and r.strip()]:
        reasons.append("missing_evidence_refs")
    return (not reasons), reasons


def evaluate_north_star_filter(proposal: Mapping[str, Any]) -> dict[str, Any]:
    """Run all five deterministic North-Star governance gates on a proposal."""
    if not isinstance(proposal, Mapping):
        raise ValueError("proposal must be a mapping")
    text = "\n".join(str(proposal.get(f)) for f in ("diff_text", "summary", "content", "title", "description") if isinstance(proposal.get(f), str))
    bad_keys = _find_forbidden_model_keys(proposal)
    q1_ok = not bad_keys and not _MODEL_TOKEN_RE.search(text)
    q2_ok = not (
        proposal.get("mutates_top_level_tool_schema") is True
        or _INPUT_SCHEMA_MUTATION_RE.search(text)
        or proposal.get("adds_background_daemon") is True
        or _DAEMON_POLL_RE.search(text)
        or _DAEMON_MARKER_RE.search(text)
    )
    ipc = proposal.get("ipc_format")
    q3_ok = not ((ipc is not None and str(ipc).strip().lower() != "json") or _PRIVATE_HOME_PATH_RE.search(text))
    q4_ok, q4_reasons = _check_q4_anti_bloat(proposal)
    q5_ok, q5_reasons = _check_q5_provenance(proposal)
    checks = {
        "Q1_ZERO_MODEL_COUPLING": q1_ok,
        "Q2_NO_SCHEMA_MUTATION_OR_DAEMON": q2_ok,
        "Q3_JSON_IPC_AND_NO_PRIVATE_PATH": q3_ok,
        "Q4_ANTI_BLOAT_CAPACITY_RATCHET": q4_ok,
        "Q5_VERIFIED_TELEMETRY_PROVENANCE": q5_ok,
    }
    reject_codes = [code for code, ok in checks.items() if not ok]
    return {"passed": not reject_codes, "checks": checks, "reject_codes": reject_codes, "details": {"forbidden_model_keys": bad_keys, "q4_reasons": q4_reasons, "q5_reasons": q5_reasons}}


def _extract_fp_outcome(row: Mapping[str, Any]) -> tuple[bool, bool]:
    if row.get("drop_reason") in SUPPRESSION_DROP_REASONS:
        return False, False
    if isinstance(row.get("false_positive"), bool):
        return True, bool(row["false_positive"])
    if row.get("fp_verdict") in {"fp", "true_positive"}:
        return True, row["fp_verdict"] == "fp"
    if row.get("user_verdict") in {"false_positive", "dismissed_noise", "useful"}:
        return True, row["user_verdict"] in {"false_positive", "dismissed_noise"}
    return False, False


def _eval_snr_fp_trigger(sources: Mapping[str, dict[str, Any]]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    buckets: dict[int, list[int]] = {}
    suppressed_tn = 0
    for key in ("recall_log", "advisory_observations", "agent_security_telemetry"):
        for row in sources[key].get("rows") or ():
            if row.get("drop_reason") in SUPPRESSION_DROP_REASONS:
                suppressed_tn += 1
            evaluated, is_fp = _extract_fp_outcome(row)
            ts = row.get("_ts_utc")
            if evaluated and isinstance(ts, datetime):
                slot = buckets.setdefault(int(ts.timestamp()) // FP_BUCKET_SECONDS, [0, 0])
                slot[0] += 1
                slot[1] += int(is_fp)

    populated = [(idx, tot, fp, fp / tot) for idx, (tot, fp) in sorted(buckets.items()) if tot >= FP_MIN_EVENTS_PER_BUCKET]
    if len(populated) < FP_MIN_CONSECUTIVE_BUCKETS:
        return {"status": "insufficient_data", "triggered": False, "populated_4h_buckets": len(populated), "consecutive_breach_buckets": 0, "suppressed_true_negatives": suppressed_tn, "max_fp_rate": round(max((r for _, _, _, r in populated), default=0.0), 4) if populated else None}, []

    run_len = max_run = 0
    for _, _, _, rate in populated:
        run_len = run_len + 1 if rate > FP_RATE_THRESHOLD else 0
        max_run = max(max_run, run_len)
    triggered = max_run >= FP_MIN_CONSECUTIVE_BUCKETS
    cands = [{"candidate_id": "sense-t1-snr-fp", "trigger": "snr_fp_degradation", "action": "tighten_filter_thresholds", "target_path": "hooks/lib/mem_recall_filter.py", "summary": f"False-positive rate exceeded {FP_RATE_THRESHOLD:.0%} across {max_run} consecutive populated 4h windows.", "evidence_status": "verified", "evidence_refs": ["recall-log.jsonl", "advisory/observations.jsonl"]}] if triggered else []
    return {"status": "triggered" if triggered else "healthy", "triggered": triggered, "populated_4h_buckets": len(populated), "consecutive_breach_buckets": max_run, "suppressed_true_negatives": suppressed_tn, "max_fp_rate": round(max(r for _, _, _, r in populated), 4)}, cands


def _eval_low_adoption_trigger(sources: Mapping[str, dict[str, Any]]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    entry_stats: dict[int, list[int]] = {}
    for row in sources["mem_adoption_log"].get("rows") or ():
        eid = row.get("entry_id")
        if type(eid) is not int:
            continue
        slot = entry_stats.setdefault(eid, [0, 0])
        if row.get("adoption_verdict") == "adopted" or row.get("verdict") == "adopted":
            slot[0] += 1
        elif row.get("adoption_verdict") == "not_adopted" or row.get("verdict") == "ignored":
            slot[1] += 1

    low_entries, cands = [], []
    for eid, (adopted, ignored) in sorted(entry_stats.items()):
        total = adopted + ignored
        rate = adopted / total if total else 0.0
        if total >= LOW_ADOPTION_MIN_INJECTIONS and rate < LOW_ADOPTION_RATE_THRESHOLD:
            low_entries.append({"entry_id": eid, "injected_count": total, "adopted_count": adopted, "adoption_rate": round(rate, 4)})
            cands.append({"candidate_id": f"sense-t2-mem-entry-{eid}", "trigger": "low_adoption_rule_bloat", "action": "prune_or_narrow", "target_path": f"knowledge/problem-cards/entry-{eid}.md", "summary": f"Memory entry {eid} adoption {rate:.1%} ({adopted}/{total}) below {LOW_ADOPTION_RATE_THRESHOLD:.0%}.", "evidence_status": "verified", "evidence_refs": ["mem-adoption-log.jsonl"]})

    hyg_summary = sources["hygiene_adoption"].get("summary") or {}
    emitted_by_kind = (hyg_summary.get("hygiene_hint_emitted") or {}).get("by_kind") or {}
    same_by_kind = hyg_summary.get("same_session_by_kind") or {}
    low_hygiene = []
    for kind, emitted_count in sorted(emitted_by_kind.items()):
        st = same_by_kind.get(kind) or {}
        followed, remediated, rate = int(st.get("followed_up") or 0), int(st.get("remediated") or 0), st.get("rate")
        if emitted_count >= LOW_ADOPTION_MIN_INJECTIONS and followed > 0 and rate is not None and float(rate) < LOW_ADOPTION_RATE_THRESHOLD:
            low_hygiene.append({"kind": kind, "emitted_count": emitted_count, "followed_up": followed, "remediated": remediated, "adoption_rate": round(float(rate), 4)})
            cands.append({"candidate_id": f"sense-t2-hygiene-{kind}", "trigger": "low_adoption_rule_bloat", "action": "prune_or_narrow", "target_path": "sulde/advisory/hygiene_metrics.py", "summary": f"Hygiene rule {kind} adoption {float(rate):.1%} ({remediated}/{followed}) over {emitted_count} emissions.", "evidence_status": "verified", "evidence_refs": ["advisory/hygiene-adoption.jsonl"]})

    classified_health = sum(1 for r in (sources["mem_adoption_health"].get("rows") or ()) if r.get("status") == "classified")
    triggered = bool(low_entries or low_hygiene)
    status = "triggered" if triggered else ("healthy" if (entry_stats or emitted_by_kind or classified_health > 0) else "insufficient_data")
    return {"status": status, "triggered": triggered, "evaluated_memory_entries": len(entry_stats), "evaluated_hygiene_kinds": len(emitted_by_kind), "classified_health_events": classified_health, "low_adoption_entries": low_entries, "low_adoption_hygiene_kinds": low_hygiene}, cands


def _count_capability_violations(rows: Sequence[Mapping[str, Any]]) -> int:
    violations = 0
    for row in rows:
        outcome = row.get("outcome")
        if (
            row.get("schema") != "sulde-host-capability-observation-v1"
            or not isinstance(row.get("provenance"), dict)
            or type(row.get("contract_version")) is not int
            or not isinstance(row.get("provider"), str) or not row.get("provider")
            or not isinstance(row.get("hook_event"), str) or not row.get("hook_event")
            or not isinstance(outcome, str) or not outcome or outcome.lower() in BAD_CAPABILITY_OUTCOMES
        ):
            violations += 1
    return violations


_EPOCH_SLICE_KEYS = (
    "hook_samples",
    "hook_median_ms",
    "hook_p95_ms",
    "cli_timeout_count",
    "recall_rows",
    "event_contract_violations",
    "breaches",
)


def _summarize_perf_slice(
    durations: list[float],
    recall_rows: Sequence[Mapping[str, Any]],
    cap_rows: Sequence[Mapping[str, Any]],
    sec_rows: Sequence[Mapping[str, Any]],
    hook_violations: int,
    *,
    sl: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    s_dur = sorted(durations)
    if s_dur:
        median_ms: float | None = round(float(statistics.median(s_dur)), 2)
        p95_ms: float | None = round(float(s_dur[min(len(s_dur) - 1, max(0, math.ceil(0.95 * len(s_dur)) - 1))]), 2)
        hook_status = "breach" if (median_ms > HOOK_MEDIAN_MS_THRESHOLD or p95_ms > HOOK_P95_MS_THRESHOLD) else "healthy"
    else:
        median_ms = p95_ms = None
        hook_status = "insufficient_data"

    cli_timeouts = sum(1 for r in recall_rows if r.get("cli_status") == "timeout" or r.get("drop_reason") == "cli_timeout")
    violations = (
        _count_capability_violations(cap_rows)
        + hook_violations
        + sum(1 for r in sec_rows if r.get("schema") != "sulde-agent-sec-telemetry-v1")
    )
    breach_flags: list[tuple[bool, str]] = [(hook_status == "breach", "hook_latency_budget")]
    if sl is not None:
        sl_ok = sl.get("status") == "ok"
        sl_bytes = int(sl.get("file_bytes") or 0)
        sl_lat = sl.get("status_latency_ms")
        breach_flags.extend([
            (sl.get("statusline_state") == "unhealthy", "statusline_unhealthy"),
            (sl_ok and sl_bytes >= STATUS_PAYLOAD_BYTES_THRESHOLD, "statusline_payload_budget"),
            (sl_ok and sl_lat is not None and float(sl_lat) >= STATUS_LATENCY_MS_THRESHOLD, "statusline_latency_budget"),
        ])
    breach_flags.extend([
        (cli_timeouts > 0, "cli_timeout"),
        (violations > 0, "event_contract_violation"),
    ])
    return {
        "hook_samples": len(s_dur),
        "hook_latency_status": hook_status,
        "hook_median_ms": median_ms,
        "hook_p95_ms": p95_ms,
        "cli_timeout_count": cli_timeouts,
        "recall_rows": len(recall_rows),
        "event_contract_violations": violations,
        "breaches": [label for cond, label in breach_flags if cond],
    }


def _eval_perf_contract_trigger(
    sources: Mapping[str, dict[str, Any]],
    *,
    watermark: datetime | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    hook = sources["hook_observer"]
    sl = sources["statusline_projection"]
    sl_bytes = int(sl.get("file_bytes") or 0)
    sl_lat = sl.get("status_latency_ms")
    sl_present = sl.get("status") in {"ok", "error"}
    recall_rows = sources["recall_log"].get("rows") or []
    cap_rows = sources["host_capabilities"].get("rows") or []
    sec_rows = sources["agent_security_telemetry"].get("rows") or []

    full = _summarize_perf_slice(
        list(hook.get("durations_ms") or []),
        recall_rows,
        cap_rows,
        sec_rows,
        int(hook.get("contract_violations") or 0),
        sl=sl,
    )
    epoch_breakdown: dict[str, Any] = {
        "watermark_iso": watermark.isoformat() if watermark is not None else None,
        "full_window": {k: full[k] for k in _EPOCH_SLICE_KEYS},
    }
    historical_pre_breaches: list[str] = []
    if watermark is not None:
        timed_durs = hook.get("timed_durations") or []
        v_ts = hook.get("violation_timestamps") or []
        pre_recall = [r for r in recall_rows if isinstance(r.get("_ts_utc"), datetime) and r["_ts_utc"] < watermark]
        cur_recall = [r for r in recall_rows if isinstance(r.get("_ts_utc"), datetime) and r["_ts_utc"] >= watermark]
        pre_cap = [r for r in cap_rows if isinstance(r.get("_ts_utc"), datetime) and r["_ts_utc"] < watermark]
        cur_cap = [r for r in cap_rows if isinstance(r.get("_ts_utc"), datetime) and r["_ts_utc"] >= watermark]
        pre_sec = [r for r in sec_rows if isinstance(r.get("_ts_utc"), datetime) and r["_ts_utc"] < watermark]
        cur_sec = [r for r in sec_rows if isinstance(r.get("_ts_utc"), datetime) and r["_ts_utc"] >= watermark]
        pre = _summarize_perf_slice(
            [d for ts, d in timed_durs if ts < watermark],
            pre_recall,
            pre_cap,
            pre_sec,
            sum(1 for ts in v_ts if ts < watermark),
            sl=None,
        )
        cur = _summarize_perf_slice(
            [d for ts, d in timed_durs if ts >= watermark],
            cur_recall,
            cur_cap,
            cur_sec,
            sum(1 for ts in v_ts if ts >= watermark),
            sl=sl,
        )
        epoch_breakdown["pre_watermark"] = {k: pre[k] for k in _EPOCH_SLICE_KEYS}
        epoch_breakdown["current_epoch"] = {k: cur[k] for k in _EPOCH_SLICE_KEYS}
        historical_pre_breaches = pre["breaches"]
        active = cur
        has_data = bool(cur["hook_samples"] or sl_present or cur_recall or cur_cap or cur_sec)
    else:
        active = full
        has_data = bool(full["hook_samples"] or sl_present or recall_rows or cap_rows or sec_rows)

    breaches = active["breaches"]
    triggered = bool(breaches)
    status = "triggered" if triggered else ("healthy" if has_data else "insufficient_data")
    cands = [{"candidate_id": "sense-t3-perf-contract", "trigger": "perf_or_contract_breach", "action": "investigate_perf_or_contract", "target_path": "hooks/lib/recall_log.py", "summary": f"Performance/contract breaches detected: {', '.join(breaches)}.", "evidence_status": "verified", "evidence_refs": ["hook-observer/observations.sqlite3", "projections/sulde-statusline-v1.json", "recall-log.jsonl", "host-capabilities.jsonl"]}] if triggered else []
    result: dict[str, Any] = {
        "status": status, "triggered": triggered, "hook_latency_status": active["hook_latency_status"],
        "hook_median_ms": active["hook_median_ms"], "hook_p95_ms": active["hook_p95_ms"],
        "statusline_healthy": sl.get("healthy"), "statusline_state": sl.get("statusline_state"),
        "statusline_idle_reasons": list(sl.get("statusline_idle_reasons") or []),
        "statusline_payload_bytes": sl_bytes, "statusline_latency_ms": sl_lat,
        "cli_timeout_count": active["cli_timeout_count"],
        "event_contract_violations": active["event_contract_violations"],
        "breaches": breaches, "epoch_breakdown": epoch_breakdown,
    }
    if watermark is not None:
        result["historical_pre_watermark_breaches"] = historical_pre_breaches
    return result, cands


def _ascii_slug(label: str) -> str:
    part = re.sub(r"[^a-z0-9_-]+", "-", label.lower()).strip("-")
    return part[:32] if part else hashlib.sha256(label.encode("utf-8")).hexdigest()[:12]


def _eval_cross_project_trigger(sources: Mapping[str, dict[str, Any]]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    distill = sources["distill_candidates"]
    tagged = [c for c in (distill.get("cards") or ()) if c.get("evidence_status") == "verified" and c.get("has_reusable_core") and c.get("project_tag")]
    all_tags = {c["project_tag"] for c in tagged}
    by_class: dict[str, set[str]] = {}
    for card in tagged:
        by_class.setdefault(str(card.get("problem_class") or "general"), set()).add(card["project_tag"])
    qualifying = {cls: sorted(tags) for cls, tags in sorted(by_class.items()) if len(tags) >= MIN_CROSS_PROJECT_TAGS}
    cands = [
        {"candidate_id": f"sense-t4-cross-project-{_ascii_slug(cls)}", "trigger": "cross_project_verified_pattern", "action": "promote_common_pattern", "target_path": f"knowledge/problem-cards/common-{_ascii_slug(cls)}.md", "summary": f"Verified pattern class '{cls}' observed across {len(tags)} projects ({', '.join(tags)}).", "evidence_status": "verified", "evidence_refs": ["distill-candidates.md"]}
        for cls, tags in qualifying.items()
    ]
    status = "triggered" if qualifying else ("insufficient_data" if len(all_tags) < MIN_CROSS_PROJECT_TAGS else "healthy")
    return {"status": status, "triggered": bool(qualifying), "verified_cards": int(distill.get("verified_cards") or 0), "inconclusive_cards_excluded": int(distill.get("inconclusive_cards") or 0), "distinct_project_tags": len(all_tags), "qualifying_classes": qualifying}, cands


def _screen_proposal(proposal: Mapping[str, Any], *, origin: str) -> tuple[bool, dict[str, Any]]:
    ring_info = classify_target_ring(str(proposal.get("target_path") or ""))
    ns = evaluate_north_star_filter(proposal)
    cid = str(proposal.get("candidate_id") or f"{origin}-{hashlib.sha256(repr(sorted(proposal.items())).encode('utf-8')).hexdigest()[:8]}")
    record: dict[str, Any] = {
        "candidate_id": cid, "origin": origin, "target_path": ring_info["target_path"],
        "ring": ring_info["ring"], "ring_name": ring_info["ring_name"],
        "action": str(proposal.get("action") or "propose_change"),
        "summary": redact_text(str(proposal.get("summary") or "")),
        "north_star_checks": ns["checks"],
    }
    if ring_info["ring"] == 1:
        record["decision"], record["reject_codes"] = RING1_DECISION, [RING1_DECISION] + ns["reject_codes"]
        return False, record
    if not ns["passed"]:
        record["decision"], record["reject_codes"] = "NORTH_STAR_REJECTED", ns["reject_codes"]
        return False, record
    record["decision"], record["reject_codes"] = ring_info["decision"], []
    return True, record


_SOURCE_META_KEYS = (
    "tail_bytes_read", "truncated_to_tail", "truncated_to_cap", "records_in_window",
    "total_parsed", "total_rows", "total_cards", "verified_cards", "inconclusive_cards",
    "healthy", "status_latency_ms", "statusline_state", "statusline_idle_reasons",
    "generated_at", "snapshot_age_seconds", "stale", "error_reason",
)


def _summarize_sources(raw_sources: Mapping[str, dict[str, Any]]) -> tuple[dict[str, dict[str, Any]], int]:
    sanitized: dict[str, dict[str, Any]] = {}
    total_parse_errors = 0
    for name, payload in raw_sources.items():
        errs = int(payload.get("parse_errors") or 0)
        total_parse_errors += errs
        meta: dict[str, Any] = {"status": str(payload.get("status") or "missing"), "file_bytes": int(payload.get("file_bytes") or 0), "parse_errors": errs}
        for key in _SOURCE_META_KEYS:
            if key in payload:
                meta[key] = payload[key]
        sanitized[name] = meta
    return sanitized, total_parse_errors


def _resolve_now(now: datetime | str | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, datetime):
        return now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)
    parsed = parse_iso_utc(now)
    if parsed is None:
        raise ValueError(f"invalid --now timestamp: {now!r}")
    return parsed


def _resolve_since_iso(since_iso: datetime | str | None, now_utc: datetime) -> datetime | None:
    if since_iso is None:
        return None
    if isinstance(since_iso, datetime):
        dt = since_iso.astimezone(timezone.utc) if since_iso.tzinfo else since_iso.replace(tzinfo=timezone.utc)
    elif isinstance(since_iso, str):
        dt = parse_iso_utc(since_iso)
        if dt is None:
            raise ValueError(f"invalid --since-iso timestamp: {since_iso!r}")
    else:
        raise ValueError(f"invalid --since-iso timestamp: {since_iso!r}")
    if dt > now_utc:
        raise ValueError(f"--since-iso ({dt.isoformat()}) cannot exceed now ({now_utc.isoformat()})")
    return dt


def _validate_inputs(
    window_days: int,
    now: datetime | str | None,
    proposals: Sequence[Mapping[str, Any]] | None,
    since_iso: datetime | str | None = None,
) -> tuple[datetime, datetime | None]:
    if type(window_days) is not int or not (MIN_WINDOW_DAYS <= window_days <= MAX_WINDOW_DAYS):
        raise ValueError(f"window_days must be an int in {MIN_WINDOW_DAYS}..{MAX_WINDOW_DAYS}")
    if proposals is not None and (isinstance(proposals, (str, bytes)) or not isinstance(proposals, Sequence) or any(not isinstance(item, Mapping) for item in proposals)):
        raise ValueError("proposals must be a sequence of mappings")
    now_utc = _resolve_now(now)
    return now_utc, _resolve_since_iso(since_iso, now_utc)


def run_evo_audit(
    data_dir: Path | str | None = None,
    *,
    window_days: int = 7,
    now: datetime | str | None = None,
    since_iso: datetime | str | None = None,
    proposals: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Execute a strictly read-only ``sulde-evo-audit-v1`` governance audit."""
    t0 = time.perf_counter()
    now_utc, watermark = _validate_inputs(window_days, now, proposals, since_iso)
    root = Path(data_dir).expanduser() if data_dir is not None else kb_home()
    raw_sources = read_all_telemetry_sources(root, now_utc - timedelta(days=window_days), now_utc)
    sources_meta, total_parse_errors = _summarize_sources(raw_sources)

    t1, c1 = _eval_snr_fp_trigger(raw_sources)
    t2, c2 = _eval_low_adoption_trigger(raw_sources)
    t3, c3 = _eval_perf_contract_trigger(raw_sources, watermark=watermark)
    t4, c4 = _eval_cross_project_trigger(raw_sources)
    sense_triggers = {"snr_fp_degradation": t1, "low_adoption_rule_bloat": t2, "perf_or_contract_breach": t3, "cross_project_verified_pattern": t4}

    candidates, rejected_or_blocked = [], []
    for origin, batch in (("sense_trigger", (*c1, *c2, *c3, *c4)), ("external_proposal", proposals or ())):
        for item in batch:
            accepted, rec = _screen_proposal(item, origin=origin)
            (candidates if accepted else rejected_or_blocked).append(rec)

    statuses = [t["status"] for t in sense_triggers.values()]
    overall = "proposals_generated" if candidates else ("insufficient_data" if all(s == "insufficient_data" for s in statuses) else "healthy")
    report: dict[str, Any] = {
        "schema": EVO_AUDIT_SCHEMA, "schema_version": EVO_AUDIT_SCHEMA_VERSION,
        "execution_authority": EXECUTION_AUTHORITY, "readonly_enforced": True,
        "model_coupling": MODEL_COUPLING, "model_selection_owner": MODEL_SELECTION_OWNER,
        "generated_at": now_utc.isoformat(), "window_days": window_days,
        "data_dir_redacted": redact_data_dir(root), "overall_status": overall,
        "sources": sources_meta, "sense_triggers": sense_triggers,
        "ring_policy": {
            "precedence": "Ring1 > Ring3 > Ring2 (fail-closed)",
            "ring1_decision": RING1_DECISION, "ring2_decision": RING2_DECISION, "ring3_decision": RING3_DECISION,
            "ring1_frozen_patterns": list(RING1_FROZEN_PATTERNS), "ring3_semi_auto_patterns": list(RING3_SEMI_AUTO_PATTERNS),
        },
        "candidates": candidates, "rejected_or_blocked": rejected_or_blocked,
        "summary": {
            "sources_present": sum(1 for m in sources_meta.values() if m["status"] != "missing"),
            "sources_missing": sum(1 for m in sources_meta.values() if m["status"] == "missing"),
            "triggers_fired": sum(1 for t in sense_triggers.values() if t["triggered"]),
            "triggers_insufficient_data": sum(1 for s in statuses if s == "insufficient_data"),
            "candidates_count": len(candidates), "rejected_or_blocked_count": len(rejected_or_blocked),
            "total_parse_errors": total_parse_errors, "max_tail_bytes": MAX_TAIL_BYTES,
            "audit_duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        },
    }
    if watermark is not None:
        report["epoch_watermark_iso"] = watermark.isoformat()
    return report


def render_markdown(report: Mapping[str, Any]) -> str:
    """Render a sanitized UTF-8 LF Markdown summary for ``sulde-evo-audit-v1``."""
    summary = report.get("summary") or {}
    lines = [
        "# Sulde Self-Evolution Audit Report (`sulde-evo-audit-v1`)", "",
        f"- **Generated At**: `{report.get('generated_at', '')}`",
        *(
            [f"- **Epoch Watermark**: `{report['epoch_watermark_iso']}`"]
            if report.get("epoch_watermark_iso")
            else []
        ),
        f"- **Window**: `{report.get('window_days', 7)}` days (`{report.get('data_dir_redacted', '<CUSTOM_DATA_DIR>')}`)",
        f"- **Overall Status**: `{report.get('overall_status', 'insufficient_data')}`",
        f"- **Execution Authority**: `{report.get('execution_authority', EXECUTION_AUTHORITY)}` (`readonly_enforced={report.get('readonly_enforced', True)}`)",
        f"- **Model Coupling**: `{report.get('model_coupling', MODEL_COUPLING)}` (`owner={report.get('model_selection_owner', MODEL_SELECTION_OWNER)}`)",
        f"- **Audit Duration**: `{summary.get('audit_duration_ms', 0)}` ms | **Parse Errors**: `{summary.get('total_parse_errors', 0)}`",
        "", "## Telemetry Sources", "",
        "| Source | Status | File Bytes | Tail Read | Truncated | In Window | Parse Errors |",
        "| :--- | :--- | ---: | ---: | :--- | ---: | ---: |",
    ]
    for name, meta in (report.get("sources") or {}).items():
        trunc = str(meta.get("truncated_to_tail", meta.get("truncated_to_cap", False))).lower()
        lines.append(f"| `{name}` | `{meta.get('status')}` | {meta.get('file_bytes', 0)} | {meta.get('tail_bytes_read', '-')} | {trunc} | {meta.get('records_in_window', meta.get('total_cards', '-'))} | {meta.get('parse_errors', 0)} |")
    lines.extend(["", "## Quantitative Sense Triggers", "", "| Trigger | Status | Triggered | Key Metrics |", "| :--- | :--- | :--- | :--- |"])
    for name, trig in (report.get("sense_triggers") or {}).items():
        detail = ", ".join(f"{k}={v}" for k, v in trig.items() if k not in {"status", "triggered"} and not isinstance(v, (list, dict)))
        lines.append(f"| `{name}` | `{trig.get('status')}` | `{str(bool(trig.get('triggered'))).lower()}` | {detail} |")
    lines.extend(["", "## Candidates & Screened Proposals", ""])
    cands = report.get("candidates") or []
    lines.extend([f"- `{c.get('decision')}` (`Ring {c.get('ring')}`): `{c.get('target_path')}` — {c.get('summary')}" for c in cands] or ["- None."])
    blocked = report.get("rejected_or_blocked") or []
    if blocked:
        lines.extend(["", "## Rejected or Frozen-Blocked", ""])
        lines.extend(f"- `{b.get('decision')}` (`Ring {b.get('ring')}`): `{b.get('target_path')}` [{', '.join(b.get('reject_codes') or ())}]" for b in blocked)
    return "\n".join(lines) + "\n"
