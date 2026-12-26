"""Isolated A/B probe runner and redacted telemetry sampler for ``sulde-upgrade-proof-v1``."""

from __future__ import annotations

import os
import sys

sys.dont_write_bytecode = True
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")

from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import re
import statistics
import subprocess
from typing import Any, Mapping, Sequence

from sulde.advisory.evo_audit_readers import (
    MAX_TAIL_BYTES,
    SENSITIVE_DROP_KEYS,
    parse_iso_utc,
    parse_row_timestamp,
    read_hygiene_adoption,
    read_jsonl_tail,
    redact_data_dir,
    redact_text,
)
from sulde.paths import kb_home

_RECALL_DROP_KEYS: frozenset[str] = SENSITIVE_DROP_KEYS | frozenset({
    "session_id", "raw_session_id", "email", "token", "authorization", "api_key", "secret", "password",
})

LOW_ADOPTION_MIN_INJECTIONS = 15
LOW_ADOPTION_RATE_THRESHOLD = 0.15
MIN_WINDOW_DAYS = 1
MAX_WINDOW_DAYS = 90
DEFAULT_WINDOW_DAYS = 14
MIN_ROUNDS = 1
MAX_ROUNDS = 25
DEFAULT_ROUNDS = 5

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_TOKEN_RE = re.compile(
    r"(?:sk-[A-Za-z0-9_-]{12,}|gh[pou]_[A-Za-z0-9]{16,}|xox[baprs]-[A-Za-z0-9-]{10,}"
    r"|Bearer\s+[A-Za-z0-9._~+/=-]{12,}|AKIA[0-9A-Z]{16})"
)
_POSIX_ABS_RE = re.compile(r"/(?:etc|var|opt|tmp|Volumes|mnt|srv|root|private)/[^\s\"'`,;)]+")
_SAFE_SLUG_RE = re.compile(r"[^a-zA-Z0-9_.-]+")


def scrub_pii(text: str) -> str:
    """Scrub OS paths, emails, and bearer/API tokens from free text."""
    if not isinstance(text, str) or not text:
        return ""
    cleaned = redact_text(text)
    cleaned = _EMAIL_RE.sub("<EMAIL_REDACTED>", cleaned)
    cleaned = _TOKEN_RE.sub("<TOKEN_REDACTED>", cleaned)
    return _POSIX_ABS_RE.sub("<PATH_REDACTED>", cleaned)


def resolve_now_utc(now: datetime | str | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, datetime):
        return now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)
    parsed = parse_iso_utc(now)
    if parsed is None:
        raise ValueError(f"invalid timestamp: {now!r}")
    return parsed


def finite_float(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        fval = float(value)
        return fval if math.isfinite(fval) else None
    return None


def percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil(pct * len(ordered)) - 1))
    return round(float(ordered[idx]), 3)


def _read_recall_log_tail(
    path: Path, window_start: datetime, window_end: datetime, *, max_bytes: int = MAX_TAIL_BYTES
) -> dict[str, Any]:
    """Read recall-log.jsonl tail strictly read-only, recording integer query_len before dropping query_head."""
    empty = {"status": "missing", "file_bytes": 0, "tail_bytes_read": 0, "truncated_to_tail": False, "rows": [], "total_parsed": 0, "records_in_window": 0, "parse_errors": 0}
    if not path.is_file():
        return empty
    try:
        fbytes = path.stat().st_size
        if fbytes == 0:
            return {**empty, "status": "empty"}
        truncated = fbytes > max_bytes
        with path.open("rb") as fh:
            if truncated:
                fh.seek(fbytes - max_bytes)
                fh.readline()
            raw = fh.read(max_bytes)
    except OSError as exc:
        return {**empty, "status": "error", "parse_errors": 1, "error_reason": type(exc).__name__}

    rows: list[dict[str, Any]] = []
    total_parsed = parse_errors = 0
    for line in raw.decode("utf-8", errors="replace").splitlines():
        if not (stripped := line.strip()):
            continue
        try:
            obj = json.loads(stripped)
        except ValueError:
            parse_errors += 1; continue
        if not isinstance(obj, dict):
            parse_errors += 1; continue
        total_parsed += 1
        ts = parse_row_timestamp(obj)
        if ts is None or not (window_start <= ts <= window_end):
            continue
        qh = obj.get("query_head")
        safe_qlen = len(qh) if isinstance(qh, str) and qh else None
        clean = {k: v for k, v in obj.items() if k not in _RECALL_DROP_KEYS}
        if safe_qlen is not None and "query_len" not in clean and "prompt_chars" not in clean:
            clean["_safe_query_len"] = safe_qlen
        clean["_ts_utc"] = ts
        rows.append(clean)
    return {
        "status": "ok" if rows else "empty", "file_bytes": fbytes, "tail_bytes_read": len(raw),
        "truncated_to_tail": truncated, "rows": rows, "total_parsed": total_parsed,
        "records_in_window": len(rows), "parse_errors": parse_errors,
    }


def _extract_recall_items(row: Mapping[str, Any]) -> tuple[list[int], list[str]]:
    mem_ids: list[int] = []
    kb_ids: list[str] = []
    for key in ("injected", "entry_ids", "injected_entry_ids", "matched_entry_ids", "selected_ids"):
        raw = row.get(key)
        if not isinstance(raw, list):
            continue
        for item in raw:
            if type(item) is int:
                mem_ids.append(item)
            elif isinstance(item, str) and item.strip():
                safe = _SAFE_SLUG_RE.sub("_", scrub_pii(item.strip())).strip("_")[:64]
                if safe:
                    kb_ids.append(safe)
    single = row.get("entry_id")
    if type(single) is int:
        mem_ids.append(single)
    return mem_ids, kb_ids


def _bucket_query_len(qlen: int) -> str:
    if qlen < 80:
        return "short_lt_80"
    if qlen < 400:
        return "medium_80_400"
    return "long_400_2000" if qlen <= 2000 else "oversized_gt_2000"


def _build_replay_probes(drop_reasons: Mapping[str, int], len_buckets: Mapping[str, int]) -> list[dict[str, Any]]:
    templates = {
        "short_lt_80": "check service status and inspect deployment config",
        "medium_80_400": "Design cross-service contract verification for producer-consumer schema drift without fake mocks.",
        "long_400_2000": "Investigate intermittent timeout and consistency failure across restarts; " + ("verify checkpoint state " * 14),
        "oversized_gt_2000": (
            '<ADDITIONAL_METADATA>{"workspace":"<REPO>","turn":2}</ADDITIONAL_METADATA>\n'
            "[Orca: Item 12 [Needs you]; coordinate via status check.]\n"
            + ("background context note line\n" * 60)
            + "Fix race condition in transaction recovery after process crash."
        ),
    }
    probes = [
        {"probe_id": f"tel-len-{bkt}", "category": "length_distribution", "observed_count": int(cnt), "synthetic_prompt": templates[bkt]}
        for bkt, cnt in sorted(len_buckets.items(), key=lambda kv: (-kv[1], kv[0]))
        if cnt > 0 and bkt in templates
    ]
    if drop_reasons.get("readonly_suppressed", 0) > 0:
        probes.append({"probe_id": "tel-drop-readonly", "category": "drop_reason_distribution", "observed_count": int(drop_reasons["readonly_suppressed"]), "synthetic_prompt": "git status && read logs only, do not modify any files"})
    if drop_reasons.get("trivial_or_noise", 0) > 0:
        probes.append({"probe_id": "tel-drop-noise", "category": "drop_reason_distribution", "observed_count": int(drop_reasons["trivial_or_noise"]), "synthetic_prompt": "ok continue"})
    return probes[:8]


def _summarize_recall_rows(
    recall_rows: Sequence[Mapping[str, Any]], obs_rows: Sequence[Mapping[str, Any]]
) -> tuple[dict[str, Any], dict[int, int], dict[str, int]]:
    drop_dist: dict[str, int] = {}
    len_buckets: dict[str, int] = {}
    inj_chars: list[float] = []
    inj_items: list[float] = []
    mem_counts: dict[int, int] = {}
    kb_counts: dict[str, int] = {}
    injected_rows = dropped_rows = cli_timeouts = 0
    for row in recall_rows:
        drop = row.get("drop_reason")
        if isinstance(drop, str) and drop.strip():
            key = _SAFE_SLUG_RE.sub("_", scrub_pii(drop.strip()).lower()).strip("_")[:48] or "other"
            drop_dist[key] = drop_dist.get(key, 0) + 1
            dropped_rows += 1
        else:
            injected_rows += 1
        if row.get("cli_status") == "timeout" or drop == "cli_timeout":
            cli_timeouts += 1
        m_ids, k_ids = _extract_recall_items(row)
        for eid in m_ids:
            mem_counts[eid] = mem_counts.get(eid, 0) + 1
        for kid in k_ids:
            kb_counts[kid] = kb_counts.get(kid, 0) + 1
        if m_ids or k_ids:
            inj_items.append(float(len(m_ids) + len(k_ids)))
        for ckey in ("injected_chars", "char_count", "context_chars", "payload_chars"):
            if (cval := finite_float(row.get(ckey))) is not None and cval >= 0:
                inj_chars.append(cval)
                break
        raw_qlen = row.get("query_len") if row.get("query_len") is not None else (row.get("prompt_chars") if row.get("prompt_chars") is not None else row.get("_safe_query_len"))
        if (qlen := finite_float(raw_qlen)) is not None and qlen >= 0:
            bkt = _bucket_query_len(int(qlen))
            len_buckets[bkt] = len_buckets.get(bkt, 0) + 1
    for row in obs_rows:
        if (cval := finite_float(row.get("injected_chars") or row.get("hint_chars"))) is not None and cval >= 0:
            inj_chars.append(cval)
    stats = {
        "total_rows": len(recall_rows), "injected_rows": injected_rows,
        "dropped_rows": dropped_rows, "cli_timeouts": cli_timeouts,
        "drop_reason_distribution": dict(sorted(drop_dist.items())),
        "query_length_buckets": dict(sorted(len_buckets.items())),
        "injected_chars_stats": {
            "count": len(inj_chars),
            "avg": round(sum(inj_chars) / len(inj_chars), 2) if inj_chars else 0.0,
            "p50": percentile(inj_chars, 0.50), "p95": percentile(inj_chars, 0.95),
            "max": round(max(inj_chars), 2) if inj_chars else 0.0,
        },
        "injected_items_stats": {
            "count": len(inj_items), "total_items": int(sum(inj_items)),
            "avg": round(sum(inj_items) / len(inj_items), 2) if inj_items else 0.0,
            "p50": percentile(inj_items, 0.50), "p95": percentile(inj_items, 0.95),
            "max": int(max(inj_items)) if inj_items else 0,
        },
    }
    return stats, mem_counts, kb_counts


def _summarize_adoption(
    recall_entry_counts: Mapping[int, int],
    recall_kb_counts: Mapping[str, int],
    adopt_rows: Sequence[Mapping[str, Any]],
    health_rows: Sequence[Mapping[str, Any]],
    hyg_summary: Mapping[str, Any],
) -> dict[str, Any]:
    adopt_counts: dict[int, list[int]] = {}
    kb_adopt_counts: dict[str, list[int]] = {}
    for row in adopt_rows:
        verdict = row.get("adoption_verdict") or row.get("verdict")
        eid = row.get("entry_id")
        if type(eid) is int:
            slot = adopt_counts.setdefault(eid, [0, 0])
            if verdict == "adopted":
                slot[0] += 1
            elif verdict in {"not_adopted", "ignored"}:
                slot[1] += 1
            continue
        raw_card = row.get("doc_id") or row.get("card_id") or (eid if isinstance(eid, str) else None)
        if isinstance(raw_card, str) and raw_card.strip():
            cid = _SAFE_SLUG_RE.sub("_", scrub_pii(raw_card.strip())).strip("_")[:64]
            if cid:
                cslot = kb_adopt_counts.setdefault(cid, [0, 0])
                if verdict == "adopted":
                    cslot[0] += 1
                elif verdict in {"not_adopted", "ignored"}:
                    cslot[1] += 1

    mem_entries = [
        {
            "entry_id": eid, "recall_injected_count": (rc := recall_entry_counts.get(eid, 0)),
            "adopted_count": (ad := adopt_counts.get(eid, [0, 0])[0]),
            "not_adopted_count": (na := adopt_counts.get(eid, [0, 0])[1]),
            "evaluated_count": (ev := ad + na), "effective_injections": max(ev, rc),
            "adoption_rate": round(ad / ev, 4) if ev > 0 else 0.0,
            "zero_hit": ev == 0 and rc > 0,
        }
        for eid in sorted(set(recall_entry_counts) | set(adopt_counts))
    ]
    kb_cards = [
        {
            "card_id": cid, "recall_injected_count": (rc := recall_kb_counts.get(cid, 0)),
            "adopted_count": (ad := kb_adopt_counts.get(cid, [0, 0])[0]),
            "not_adopted_count": (na := kb_adopt_counts.get(cid, [0, 0])[1]),
            "evaluated_count": (ev := ad + na), "effective_injections": max(ev, rc),
            "adoption_rate": round(ad / ev, 4) if ev > 0 else 0.0,
            "zero_hit": ev == 0 and rc > 0,
        }
        for cid in sorted(set(recall_kb_counts) | set(kb_adopt_counts))
    ]

    emitted_map = (hyg_summary.get("hygiene_hint_emitted") or {}).get("by_kind") or {}
    same_map = hyg_summary.get("same_session_by_kind") or {}
    hyg_kinds: dict[str, dict[str, Any]] = {}
    for kind, emitted in sorted(emitted_map.items()):
        safe_kind = _SAFE_SLUG_RE.sub("_", scrub_pii(str(kind))).strip("_")[:64] or "unknown"
        st = same_map.get(kind) or {}
        followed, remediated = int(st.get("followed_up") or 0), int(st.get("remediated") or 0)
        raw_rate = finite_float(st.get("rate"))
        rate = round(raw_rate, 4) if raw_rate is not None else (0.0 if followed == 0 else round(remediated / followed, 4))
        hyg_kinds[safe_kind] = {
            "kind": safe_kind, "emitted_count": int(emitted),
            "followed_up": followed, "remediated": remediated,
            "adoption_rate": rate, "zero_hit": followed == 0 and remediated == 0 and int(emitted) > 0,
        }
    return {
        "memory_entries": mem_entries,
        "kb_cards": kb_cards,
        "hygiene_kinds": hyg_kinds,
        "health_total_rows": len(health_rows),
        "health_classified_count": sum(1 for r in health_rows if r.get("status") == "classified"),
    }


def sample_redacted_telemetry(
    data_dir: Path | str | None,
    *,
    window_days: int = DEFAULT_WINDOW_DAYS,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    """Read and redact bounded local telemetry without mutating any files."""
    if type(window_days) is not int or not (MIN_WINDOW_DAYS <= window_days <= MAX_WINDOW_DAYS):
        raise ValueError(f"window_days must be an int in {MIN_WINDOW_DAYS}..{MAX_WINDOW_DAYS}")
    now_utc = resolve_now_utc(now)
    win_start = now_utc - timedelta(days=window_days)
    root = Path(data_dir).expanduser() if data_dir is not None else kb_home()

    raw = {
        "recall_log": _read_recall_log_tail(root / "recall-log.jsonl", win_start, now_utc),
        "mem_adoption_log": read_jsonl_tail(root / "mem-adoption-log.jsonl", win_start, now_utc),
        "mem_adoption_health": read_jsonl_tail(root / "mem-adoption-health.jsonl", win_start, now_utc),
        "advisory_observations": read_jsonl_tail(root / "advisory" / "observations.jsonl", win_start, now_utc),
        "hygiene_adoption": read_hygiene_adoption(root, win_start, now_utc),
    }
    sources = {
        name: {
            "status": str(src.get("status") or "missing"),
            "file_bytes": int(src.get("file_bytes") or 0),
            "tail_bytes_read": int(src.get("tail_bytes_read") or 0),
            "truncated_to_tail": bool(src.get("truncated_to_tail", False)),
            "records_in_window": int(src.get("records_in_window") or 0),
            "parse_errors": int(src.get("parse_errors") or 0),
        }
        for name, src in raw.items()
    }
    recall_stats, mem_counts, kb_counts = _summarize_recall_rows(
        raw["recall_log"].get("rows") or (), raw["advisory_observations"].get("rows") or ()
    )
    adoption_stats = _summarize_adoption(
        mem_counts, kb_counts,
        raw["mem_adoption_log"].get("rows") or (),
        raw["mem_adoption_health"].get("rows") or (),
        raw["hygiene_adoption"].get("summary") or {},
    )
    probes = _build_replay_probes(recall_stats["drop_reason_distribution"], recall_stats["query_length_buckets"])
    return {
        "data_dir_redacted": redact_data_dir(root), "window_days": window_days,
        "generated_at": now_utc.isoformat(), "max_tail_bytes": MAX_TAIL_BYTES,
        "sources": sources, "recall_stats": recall_stats,
        "adoption_stats": adoption_stats, "replay_probes": probes,
    }


def _collect_eviction_items(
    items: Sequence[Any], *, source_kind: str, id_key: str, id_prefix: str, evidence_refs: list[str]
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        inj = int(item.get("effective_injections") or item.get("injected_count") or 0)
        adopted, rate = int(item.get("adopted_count") or 0), float(item.get("adoption_rate") or 0.0)
        zero_hit = bool(item.get("zero_hit")) or (adopted == 0 and inj >= LOW_ADOPTION_MIN_INJECTIONS)
        if inj >= LOW_ADOPTION_MIN_INJECTIONS and (rate < LOW_ADOPTION_RATE_THRESHOLD or zero_hit):
            out.append({
                "source_kind": source_kind, "item_id": f"{id_prefix}:{item.get(id_key)}",
                "injected_count": inj, "adopted_count": adopted,
                "wasted_injections": max(0, inj - adopted), "adoption_rate": round(rate, 4),
                "zero_hit": zero_hit,
                "recommended_action": "evict_or_demote" if (zero_hit or rate < 0.05) else "narrow_or_evict",
                "evidence_refs": evidence_refs,
            })
    return out


def diagnose_low_adoption_evictions(telemetry: Mapping[str, Any]) -> dict[str, Any]:
    """Identify high-noise rules/memory entries/KB cards for eviction/narrowing sorted by waste."""
    adoption = telemetry.get("adoption_stats") if isinstance(telemetry, Mapping) else {}
    adoption = adoption if isinstance(adoption, Mapping) else {}
    candidates = [
        *_collect_eviction_items(adoption.get("memory_entries") or (), source_kind="memory_entry", id_key="entry_id", id_prefix="entry", evidence_refs=["recall-log.jsonl", "mem-adoption-log.jsonl"]),
        *_collect_eviction_items(adoption.get("kb_cards") or (), source_kind="kb_card", id_key="card_id", id_prefix="kb", evidence_refs=["recall-log.jsonl"]),
    ]

    hyg_kinds = adoption.get("hygiene_kinds") or {}
    if isinstance(hyg_kinds, Mapping):
        for kind, st in sorted(hyg_kinds.items()):
            if not isinstance(st, Mapping):
                continue
            emitted, remediated = int(st.get("emitted_count") or 0), int(st.get("remediated") or 0)
            rate = float(st.get("adoption_rate") or 0.0)
            zero_hit = bool(st.get("zero_hit")) or (remediated == 0 and emitted >= LOW_ADOPTION_MIN_INJECTIONS)
            if emitted >= LOW_ADOPTION_MIN_INJECTIONS and (rate < LOW_ADOPTION_RATE_THRESHOLD or zero_hit):
                candidates.append({
                    "source_kind": "hygiene_rule",
                    "item_id": f"hygiene:{kind}",
                    "injected_count": emitted,
                    "adopted_count": remediated,
                    "wasted_injections": max(0, emitted - remediated),
                    "adoption_rate": round(rate, 4),
                    "zero_hit": zero_hit,
                    "recommended_action": "evict_or_demote" if (zero_hit or rate < 0.05) else "narrow_or_evict",
                    "evidence_refs": ["advisory/hygiene-adoption.jsonl"],
                })

    candidates.sort(key=lambda c: (-c["wasted_injections"], -c["injected_count"], c["item_id"]))
    return {
        "min_injections_threshold": LOW_ADOPTION_MIN_INJECTIONS,
        "adoption_rate_threshold": LOW_ADOPTION_RATE_THRESHOLD,
        "total_eviction_candidates": len(candidates),
        "total_wasted_injections": sum(c["wasted_injections"] for c in candidates),
        "eviction_candidates": candidates,
    }


_HOTPATH_BATTERY: tuple[tuple[str, bool], ...] = (
    ('<ADDITIONAL_METADATA>{"workspace":"<REPO>","turn":1}</ADDITIONAL_METADATA>\n[Your SOUL.md was updated]\n<<<\npolicy line\n>>>\n\n[Orca: Item 1 [Needs you]]\nDesign a distributed state machine for idempotent retry recovery across restarts.', True),
    ("Implement an AI agent tool middleware with MCP inputSchema validation and RAG citation grounding.", True),
    ("Fix cross-service contract drift between event producer and consumer parser without fake mocks.", False),
    ("Refactor multi-worker process lifecycle ownership and inject timeout/disconnect fault tests.", False),
    ("ok continue", False),
    ("git status and read logs only, do not modify any files", True),
    ("please pause the current task immediately", False),
    (
        "──── From: STRUCTWORKER_01 (completed) ────\n"
        "Subject: Multi-replica SQLite lock architecture remediation proposal ready\n"
        "────────────────────────\n\n"
        "> Replying to the earlier message from coordinator\n"
        "> 请确认是否按此架构改造方案实施修复\n\n"
        "按照建议来实施",
        False,
    ),
    ("[Orca sent an automated update for Item 190]\n> Replying to the earlier message from owner\n> 请选择修复方案 A 或 B\n\n方案 A", False),
    ("Investigate latency spike in checkout pipeline: " + ("trace span metadata " * 120) + "why does p95 exceed 400ms?", False),
)

_CHILD_PROBE_SCRIPT = r'''
import importlib, importlib.util, json, os, sys, tempfile, time
from pathlib import Path

sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
cfg = json.loads(sys.stdin.read())
root = Path(cfg["target_root"]).resolve()

def _clean_path():
    out = [str(root)]
    for entry in sys.path:
        if not entry:
            continue
        p = Path(entry)
        try:
            rp = p.resolve()
        except OSError:
            continue
        if rp == root or (rp / "sulde").exists():
            continue
        out.append(entry)
    sys.path[:] = out

_clean_path()

def _load_mod(path, name):
    spec = importlib.util.spec_from_file_location(name, str(path))
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod

def _check_caps():
    specs = ("evo_audit", "ai_eval_qa", "upgrade_proof", "sealed_rollback")
    details, total, passed = {}, 0, 0
    for cap in specs:
        mname = f"sulde.advisory.{cap}"
        try:
            mod = importlib.import_module(mname)
        except ModuleNotFoundError as exc:
            if exc.name in {mname, "sulde.advisory", "sulde"}:
                details[cap] = "absent"
                continue
            total += 1
            details[cap] = f"failed:{exc}"
            continue
        except Exception as exc:
            total += 1
            details[cap] = f"failed:{type(exc).__name__}"
            continue
        total += 1
        ok = False
        try:
            if cap == "evo_audit":
                ok = (
                    getattr(mod, "EVO_AUDIT_SCHEMA", None) == "sulde-evo-audit-v1"
                    and getattr(mod, "EXECUTION_AUTHORITY", None) == "none_advisory_v1"
                    and getattr(mod, "MODEL_COUPLING", None) == "none_external_only"
                    and mod.classify_target_ring("CANON.md").get("ring") == 1
                    and mod.evaluate_north_star_filter({"target_path": "sulde/advisory/x.py", "model": "bad"}).get("passed") is False
                )
            elif cap == "ai_eval_qa":
                ok = (
                    getattr(mod, "SCHEMA", None) == "sulde-ai-eval-qa-v1"
                    and getattr(mod, "EXECUTION_AUTHORITY", None) == "none_advisory_v1"
                    and getattr(mod, "MODEL_COUPLING", None) == "none_external_only"
                    and mod.validate_post_mutation_numbering([{"window_id": "w1", "items": [{"label": "#01", "v": 1}]}]) == ()
                    and mod.validate_post_mutation_numbering([{"window_id": "w1", "items": [{"label": "#01", "_injected_fault": True}]}]) == ("w1",)
                )
            elif cap == "upgrade_proof":
                base_m = {"fp_rate": 0.0, "positive_recall": 1.0, "perf_resilience_ok": True, "anti_goodhart_ok": True, "p50_ms": 1.0, "p95_ms": 2.0, "peak_pre_invocation_chars": 400, "avg_pre_invocation_chars": 200}
                ok = (
                    getattr(mod, "UPGRADE_PROOF_SCHEMA", None) == "sulde-upgrade-proof-v1"
                    and getattr(mod, "EXECUTION_AUTHORITY", None) == "none_advisory_v1"
                    and getattr(mod, "MODEL_COUPLING", None) == "none_external_only"
                    and mod.evaluate_pareto_verdict(base_m, base_m, {"valid": False}).get("verdict") == "NEGATIVE_REGRESSION"
                )
            elif cap == "sealed_rollback":
                with tempfile.TemporaryDirectory(prefix="sulde-cap-rb-") as ctmp:
                    cr = Path(ctmp).resolve()
                    td, sh, sd = cr / "tgt", cr / "home", cr / "snaps"
                    td.mkdir(); sh.mkdir()
                    (td / "a.txt").write_text("v1\n", encoding="utf-8", newline="\n")
                    (sh / "host-features.json").write_text('{"agy":false,"claude":true}\n', encoding="utf-8", newline="\n")
                    snap = mod.snapshot_previous_release(sd, {"python_site": td}, sh)
                    chk1 = mod.verify_snapshot_integrity(sd)
                    (td / "a.txt").write_text("v2-mut\n", encoding="utf-8", newline="\n")
                    (sh / "host-features.json").write_text('{"agy":true,"claude":false}\n', encoding="utf-8", newline="\n")
                    rb = mod.rollback_to_snapshot(sd)
                    arch_f = Path(snap["snapshot_path"]) / "targets" / "python_site" / "a.txt"
                    arch_f.write_text("tampered\n", encoding="utf-8", newline="\n")
                    chk2 = mod.verify_snapshot_integrity(sd)
                    ok = (
                        getattr(mod, "SEALED_SNAPSHOT_SCHEMA", None) == "sulde-sealed-snapshot-v1"
                        and isinstance(chk1, dict) and chk1.get("valid") is True
                        and isinstance(rb, dict) and rb.get("verified_post_rollback") is True
                        and (td / "a.txt").read_text(encoding="utf-8") == "v1\n"
                        and (sh / "host-features.json").read_text(encoding="utf-8") == '{"agy":false,"claude":true}\n'
                        and isinstance(chk2, dict) and chk2.get("valid") is False
                    )
        except Exception as exc:
            details[cap] = f"failed:{type(exc).__name__}"
            continue
        if ok:
            passed += 1
            details[cap] = "verified"
        else:
            details[cap] = "failed:invariant"
    return {
        "verified_capabilities": passed,
        "capability_checks_passed": passed,
        "capability_checks_total": total,
        "capability_self_check_pass_rate": round(passed / total, 4) if total > 0 else 1.0,
        "capability_details": details,
    }

if cfg["mode"] == "golden_and_caps":
    runner = _load_mod(root / "tests" / "golden_replay" / "replay_runner.py", "sulde_ab_golden_runner")
    if runner is None:
        print(json.dumps({"ok": False, "error": "golden_runner_missing"})); raise SystemExit(0)
    rep = runner.run_golden_replay(root / "tests" / "golden_replay")
    ag = runner.run_anti_goodhart_probes(root / "tests" / "golden_replay")
    print(json.dumps({
        "ok": True, "fp_rate": float(rep.get("fp_rate", 1.0)), "positive_recall": float(rep.get("positive_recall", 0.0)),
        "perf_resilience_ok": bool(rep.get("perf_resilience_ok", False)), "golden_gate_pass": bool(rep.get("gate_pass", False)),
        "golden_counts": rep.get("counts", {}), "golden_failure_reasons": list(rep.get("failure_reasons", [])),
        "anti_goodhart_ok": bool(ag.get("all_hard_failed", False)), **_check_caps(),
    }))
    raise SystemExit(0)

from sulde.advisory import agent_security_hint, host_envelope, problem_triage
pnoise = _load_mod(root / "hooks" / "lib" / "prompt_noise.py", "sulde_ab_prompt_noise")
battery = [(str(p), bool(ai)) for p, ai in cfg["battery"]]
battery.extend((sp, False) for pr in (cfg.get("telemetry_probes") or ()) if isinstance(pr, dict) and isinstance(sp := pr.get("synthetic_prompt"), str) and sp)
inner_iters = max(1, int(cfg.get("inner_iters", 15)))
with tempfile.TemporaryDirectory(prefix="sulde-ab-ws-") as tmp:
    ai_ws, plain_ws = Path(tmp) / "ai", Path(tmp) / "plain"
    ai_ws.mkdir(); plain_ws.mkdir()
    (ai_ws / "pyproject.toml").write_text('[project]\ndependencies = ["fastmcp>=1.0"]\n', encoding="utf-8")
    (plain_ws / "pyproject.toml").write_text('[project]\ndependencies = []\n', encoding="utf-8")
    def _run_once(record_chars=False):
        chars = []
        for text, use_ai in battery:
            host_envelope.strip_host_envelope(text)
            th, _ = problem_triage.evaluate_triage_hint(text)
            sh, _ = agent_security_hint.evaluate_agent_security_hint(text, cwd=ai_ws if use_ai else plain_ws)
            if pnoise is not None:
                pnoise.is_recall_noise(text); pnoise.is_monitoring_or_dispatch_prompt(text); pnoise.bounded_recall_query(text)
            if record_chars:
                chars.append(len(th) + len(sh))
        return chars
    turn_chars = _run_once(record_chars=True)
    iter_ms = sorted(((time.perf_counter(), _run_once(record_chars=False), time.perf_counter()) for _ in range(inner_iters)), key=lambda t: t[2] - t[0])
    mid = iter_ms[len(iter_ms) // 2]
    elapsed_ms = round((mid[2] - mid[0]) * 1000.0, 4)
print(json.dumps({"ok": True, "latency_ms": elapsed_ms, "peak_pre_invocation_chars": max(turn_chars) if turn_chars else 0, "avg_pre_invocation_chars": round(sum(turn_chars) / len(turn_chars), 2) if turn_chars else 0.0, "battery_size": len(turn_chars)}))
'''

def _invoke_isolated_probe(target_root: Path, payload: Mapping[str, Any], *, timeout_s: int = 120) -> dict[str, Any]:
    env = {k: v for k, v in os.environ.items() if k not in {"PYTHONPATH", "SULDE_ALLOW_BYTECODE"}}
    env.update({"PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": str(target_root), "SULDE_RUNTIME_ROOT": str(target_root), "SULDE_TEST_MODE": "1", "PYTHONIOENCODING": "utf-8"})
    proc = subprocess.run([sys.executable, "-B", "-c", _CHILD_PROBE_SCRIPT], input=json.dumps(payload, ensure_ascii=False), cwd=str(target_root), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout_s, check=False)
    if proc.returncode != 0:
        return {"ok": False, "error": f"probe_exit_{proc.returncode}:{scrub_pii(proc.stderr.strip()[-240:])}"}
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    if not lines:
        return {"ok": False, "error": "probe_empty_stdout"}
    try:
        parsed = json.loads(lines[-1])
    except json.JSONDecodeError as exc:
        return {"ok": False, "error": f"probe_invalid_json:{type(exc).__name__}"}
    return parsed if isinstance(parsed, dict) else {"ok": False, "error": "probe_non_dict"}

def _merge_target_metrics(golden: Mapping[str, Any], hot_runs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    latencies = [float(r["latency_ms"]) for r in hot_runs if r.get("ok") and finite_float(r.get("latency_ms")) is not None]
    peaks = [int(r.get("peak_pre_invocation_chars", 0)) for r in hot_runs if r.get("ok")]
    avgs = [float(r.get("avg_pre_invocation_chars", 0.0)) for r in hot_runs if r.get("ok")]
    ok = bool(golden.get("ok")) and len(latencies) == len(hot_runs) and bool(latencies)
    return {
        "probe_ok": ok, "probe_error": None if ok else str(golden.get("error") or "hotpath_probe_failed"),
        "fp_rate": float(golden.get("fp_rate", 1.0)), "positive_recall": float(golden.get("positive_recall", 0.0)),
        "perf_resilience_ok": bool(golden.get("perf_resilience_ok", False)), "anti_goodhart_ok": bool(golden.get("anti_goodhart_ok", False)),
        "golden_gate_pass": bool(golden.get("golden_gate_pass", False)), "golden_counts": dict(golden.get("golden_counts") or {}),
        "golden_failure_reasons": list(golden.get("golden_failure_reasons") or []),
        "p50_ms": round(float(statistics.median(latencies)), 3) if latencies else 0.0, "p95_ms": percentile(latencies, 0.95) if latencies else 0.0,
        "round_latencies_ms": [round(x, 3) for x in latencies],
        "peak_pre_invocation_chars": max(peaks) if peaks else 0, "avg_pre_invocation_chars": round(sum(avgs) / len(avgs), 2) if avgs else 0.0,
        "verified_capabilities": int(golden.get("verified_capabilities", 0)), "capability_checks_passed": int(golden.get("capability_checks_passed", 0)),
        "capability_checks_total": int(golden.get("capability_checks_total", 0)), "capability_self_check_pass_rate": float(golden.get("capability_self_check_pass_rate", 0.0)),
        "capability_details": dict(golden.get("capability_details") or {}),
    }

def run_interleaved_ab_benchmark(
    base_root: Path | str, candidate_root: Path | str, *, rounds: int = DEFAULT_ROUNDS,
    telemetry_probes: Sequence[Mapping[str, Any]] = (), timeout_s: int = 120,
) -> dict[str, Any]:
    """Run isolated python -B A/B evaluation with 1 warmup pair + interleaved rounds."""
    if type(rounds) is not int or not (MIN_ROUNDS <= rounds <= MAX_ROUNDS):
        raise ValueError(f"rounds must be an int in {MIN_ROUNDS}..{MAX_ROUNDS}")
    b_root, c_root = Path(base_root).expanduser().resolve(), Path(candidate_root).expanduser().resolve()
    base_golden = _invoke_isolated_probe(b_root, {"mode": "golden_and_caps", "target_root": str(b_root)}, timeout_s=timeout_s)
    cand_golden = _invoke_isolated_probe(c_root, {"mode": "golden_and_caps", "target_root": str(c_root)}, timeout_s=timeout_s)
    hot_base_cfg = {"mode": "hotpath", "target_root": str(b_root), "battery": list(_HOTPATH_BATTERY), "telemetry_probes": list(telemetry_probes), "inner_iters": 15}
    hot_cand_cfg = {"mode": "hotpath", "target_root": str(c_root), "battery": list(_HOTPATH_BATTERY), "telemetry_probes": list(telemetry_probes), "inner_iters": 15}
    _invoke_isolated_probe(b_root, hot_base_cfg, timeout_s=timeout_s)
    _invoke_isolated_probe(c_root, hot_cand_cfg, timeout_s=timeout_s)
    base_runs, cand_runs, schedule = [], [], []
    for idx in range(rounds):
        if idx % 2 == 0:
            schedule.append("A->B"); base_runs.append(_invoke_isolated_probe(b_root, hot_base_cfg, timeout_s=timeout_s)); cand_runs.append(_invoke_isolated_probe(c_root, hot_cand_cfg, timeout_s=timeout_s))
        else:
            schedule.append("B->A"); cand_runs.append(_invoke_isolated_probe(c_root, hot_cand_cfg, timeout_s=timeout_s)); base_runs.append(_invoke_isolated_probe(b_root, hot_base_cfg, timeout_s=timeout_s))
    return {"warmup_pairs": 1, "rounds": rounds, "schedule": schedule, "battery_prompts": len(_HOTPATH_BATTERY) + len(telemetry_probes), "base": _merge_target_metrics(base_golden, base_runs), "candidate": _merge_target_metrics(cand_golden, cand_runs)}
