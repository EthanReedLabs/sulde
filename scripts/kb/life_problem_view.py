"""Bounded read-only problem interpretation; never verification or authority."""
from datetime import datetime, timezone
import hashlib
import importlib
from itertools import islice
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time


def _load_sibling(name: str):
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name != name or name in sys.modules:
            raise
        loader = sys.modules.get("sulde.loader") or importlib.import_module("sulde.loader")
        return loader.load_module(Path(__file__).resolve().with_name(f"{name}.py"), name=name)

MAX_EVENTS = 128
MAX_PROBLEMS = 32
COMPACT_EVENT_IDS = 3
COMPACT_SOURCES = 3
COMPACT_TASK_ISSUES = 5
COMPACT_SUMMARY_CHARS = 160
MAX_LOG_BYTES = 1024 * 1024
MAX_LOG_FILES = 6
MAX_LOG_BEATS = 512
QUERY_SECONDS = .1
HEARTBEAT_MAX_AGE = 12 * 3600  # Two default six-hour intervals, not a liveness verdict.
REASONS = {
    "self_fixed_sections_changed": "fixed_sections_changed",
    "LLM command failed: TimeoutExpired": "provider_timeout",
    "LLM SELF content and observation must be non-empty strings": "response_empty",
}
CODES = set(REASONS.values()) | {"provider_exit", "response_too_large", "unknown"}
HEX = re.compile(r"[0-9a-f]{64}")
HEADER = re.compile(r"^## Beat ([1-9][0-9]*) — ([^\n]{1,64})\n", re.M)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def reason_code(reason):
    if not isinstance(reason, str):
        return "unknown"
    if reason in REASONS:
        return REASONS[reason]
    if re.fullmatch(r"LLM command exited -?[0-9]+", reason):
        return "provider_exit"
    if re.fullmatch(r"self_md exceeds [0-9]+ characters \([0-9]+\)", reason):
        return "response_too_large"
    return "unknown"


def bounded_bytes(path, limit):
    if path.is_symlink():
        raise ValueError("source_symlink")
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        if before.st_size > limit:
            raise ValueError("source_limit")
        raw = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
    if len(raw) > limit or (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise ValueError("source_changed_or_oversized")
    return raw


def heartbeat_fact(home):
    try:
        raw = bounded_bytes(home / "heartbeat-state.json", 65536)
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("invalid_state")
        return value, digest(raw), None
    except FileNotFoundError:
        return {}, None, "missing"
    except (OSError, ValueError):
        return {}, None, "unavailable"


def timestamp(value):
    if not isinstance(value, str):
        raise ValueError("invalid_time")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("time_without_zone")
    return parsed


def latest_run(home):
    state, source, error = heartbeat_fact(home)
    result = {"scope": "heartbeat_only", "result": "unknown", "at": None,
              "freshness": "unknown", "age_seconds": None, "max_age_seconds": HEARTBEAT_MAX_AGE,
              "source_sha256": source, "reason_code": "unknown"}
    if error:
        result["observation"] = error
        return result
    mode = state.get("last_mode")
    if not isinstance(mode, str) or mode not in {"result", "degraded"}:
        result["observation"] = "invalid_state"
        return result
    result.update(result=mode, reason_code=reason_code(state.get("last_degraded_reason")))
    try:
        at = timestamp(state.get("last_ts"))
        age = (datetime.now(timezone.utc) - at).total_seconds()
        result.update(at=at.isoformat(), age_seconds=round(age, 3), observation="observed")
        if age < 0:
            result["observation"] = "future_timestamp"
        else:
            result["freshness"] = "fresh" if age <= HEARTBEAT_MAX_AGE else "stale"
    except ValueError:
        result["observation"] = "invalid_time"
    return result


class LegacyReasons:
    """At most six bounded files, shared by all problems in this one read."""
    def __init__(self, home, deadline):
        self.home = home
        self.deadline = deadline
        self.files = {}

    def lookup(self, event):
        try:
            at = timestamp(event.get("at"))
            # Match heartbeat.append_observation, which partitions in host time.
            name = "observations-" + at.astimezone().strftime("%Y%m") + ".md"
            if name not in self.files:
                if len(self.files) >= MAX_LOG_FILES:
                    return "unknown", None
                self.files[name] = None  # Failed reads consume the same finite budget.
                raw = bounded_bytes(self.home / "heartbeat" / name, MAX_LOG_BYTES)
                text = raw.decode("utf-8")
                file_sha = digest(raw)
                headings = list(islice(HEADER.finditer(text), MAX_LOG_BEATS+1))
                if len(headings) > MAX_LOG_BEATS:
                    return "unknown", None
                rows = {}
                for index, heading in enumerate(headings):
                    if time.monotonic() > self.deadline:
                        raise ValueError("query_budget")
                    end = headings[index+1].start() if index+1 < len(headings) else len(text)
                    body = text[heading.end():end]
                    lines = [line for line in body.splitlines() if line.startswith("机器观察（degraded）：")]
                    code = "unknown"
                    if len(lines) == 1 and "; reason=" in lines[0]:
                        code = reason_code(lines[0].rsplit("; reason=", 1)[1].strip())
                    key = (heading[2].strip(), digest(heading[1].encode()))
                    value = (code, {"kind": "heartbeat_observation", "file": name,
                                    "sha256": file_sha, "section_sha256": digest(body.encode())})
                    rows[key] = ("unknown", None) if key in rows else value
                self.files[name] = rows
            rows = self.files[name] or {}
            return rows.get((event.get("at"), event.get("call_id")), ("unknown", None))
        except (OSError, ValueError, UnicodeError, OverflowError):
            return "unknown", None


def event_reason(event, legacy):
    if event.get("error_category") != "heartbeat_generation_degraded":
        return "unknown", None
    if "reason_code" not in event:
        return legacy.lookup(event)
    source = event.get("reason_source")
    code = event.get("reason_code")
    if (not isinstance(code, str) or code not in CODES or not isinstance(source, dict) or source.get("kind") != "heartbeat_state"
            or not isinstance(source.get("sha256"), str) or not HEX.fullmatch(source["sha256"])
            or type(source.get("sequence")) is not int or source["sequence"] <= 0
            or digest(str(source["sequence"]).encode()) != event.get("call_id")):
        return "unknown", None
    return code, {k: source[k] for k in ("kind", "sha256", "sequence")}


def verified_repair(row):
    receipt = row.get("verification")
    commit = row.get("repair_commit")
    if (not isinstance(receipt, dict) or receipt.get("status") != "passed"
            or not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40,64}", commit)
            or receipt.get("sourceVersion") != commit
            or receipt.get("generatorVersion") != "sulde-life-problems-v1"
            or type(receipt.get("exit_code")) is not int or receipt["exit_code"] != 0
            or receipt.get("observation") != {"before": "observed", "after": "observed"}
            or not isinstance(receipt.get("verifier_argv_sha256"), str)
            or not HEX.fullmatch(receipt["verifier_argv_sha256"])):
        return None
    try:
        timestamp(receipt.get("observed_at"))
    except ValueError:
        return None
    return {"problem_id": row["id"], "scope": "legacy_problem_receipt", "repair_commit": commit,
            "basis": "existing_receipt_not_rerun",
            "observed_at": receipt.get("observed_at"), "receipt_sha256": digest(json.dumps(receipt, sort_keys=True).encode()),
            "currently_closed": row.get("status") == "closed" and row.get("evidence_status") == "verified",
            "reason_specific_verification": False}


def _compact_reason_groups(groups):
    compacted = []
    for group in groups:
        event_ids = group.get("event_ids") or []
        sources = group.get("sources") or []
        compacted.append({
            "reason_code": group.get("reason_code"),
            "occurrences": group.get("occurrences"),
            "event_ids": event_ids[:COMPACT_EVENT_IDS],
            "event_ids_total": len(event_ids),
            "event_ids_truncated": len(event_ids) > COMPACT_EVENT_IDS,
            "sources": sources[:COMPACT_SOURCES],
            "sources_total": len(sources),
            "sources_truncated": len(sources) > COMPACT_SOURCES,
        })
    return compacted


def _compact_task_issues(items):
    ordered = sorted(
        items,
        key=lambda item: (str(item.get("last_seen") or ""), str(item.get("problem_id") or "")),
        reverse=True,
    )
    ordered.sort(key=lambda item: 0 if item.get("status") == "open" else 1)
    slim = []
    for item in ordered[:COMPACT_TASK_ISSUES]:
        raw_summary = item.get("summary")
        summary = raw_summary[:COMPACT_SUMMARY_CHARS] if isinstance(raw_summary, str) else raw_summary
        slim.append({
            "problem_id": item.get("problem_id"), "status": item.get("status"),
            "kind": item.get("kind"), "occurrences": item.get("occurrences"),
            "first_seen": item.get("first_seen"), "last_seen": item.get("last_seen"),
            "summary": summary, "identity_scope": item.get("identity_scope"),
            "reference_validity": item.get("reference_validity"),
            "independently_verified": item.get("independently_verified"),
            "scope": item.get("scope"),
        })
    return slim, len(items), len(items) > COMPACT_TASK_ISSUES


def assessment(home, rows, connection=None, *, unavailable=False, compact: bool = False, archived_historical_count: int = 0):
    result = {"scope": "advisory_only", "status": "unavailable" if unavailable else "observed" if connection else "unobserved",
              "latest_run": latest_run(home), "historical_unsettled": [], "verified_repairs": [], "verification_gaps": [],
              "archived_historical_count": archived_historical_count,
              "classification_complete": not unavailable, "execution_authority": False,
              "limits": {"problems": MAX_PROBLEMS, "events_per_problem": MAX_EVENTS, "query_seconds": QUERY_SECONDS,
                         "log_files": MAX_LOG_FILES, "bytes_per_log": MAX_LOG_BYTES, "beats_per_log": MAX_LOG_BEATS}}
    if not connection:
        if compact:
            result.update(task_issues_total=0, task_issues_truncated=False)
        return result
    deadline = time.monotonic() + QUERY_SECONDS
    legacy = LegacyReasons(home, deadline)
    connection.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
    try:
        for row in rows[:MAX_PROBLEMS]:
            if row.get("schema") == "sulde-task-issue-v1":
                # Runtime issue handling is not a legacy verifier receipt. Do
                # not upgrade a referenced Agent review to independent proof.
                _row = _load_sibling("task_issues")._row
                try:
                    _row(json.dumps(row))
                except (ValueError, TypeError, KeyError):
                    result["verification_gaps"].append({"problem_id": row.get("id"), "reason": "task_issue_invalid"})
                    result["classification_complete"] = False
                    continue
                target = row.get("target")
                disposition = row.get("disposition")
                # This global view has no selected workspace for evidence
                # readback. Preserve the report, including a historical close,
                # without promoting it to a current scoped review.
                reference_reason = ("no_disposition" if disposition is None else
                    "workspace_readback_required" if isinstance(disposition, dict) and disposition.get("evidence") else
                    "no_evidence_references")
                result.setdefault("task_issues", []).append({
                    "problem_id": row.get("id"), "status": row.get("status"),
                    "occurrence_id": row.get("occurrence_id"), "target": target,
                    "identity_scope": "task" if target and target.get("task_key") else "session_only" if target else "unbound",
                    "kind": row.get("kind"), "occurrences": row.get("occurrences"),
                    "origin": row.get("origin"), "invariant": row.get("invariant"),
                    "first_seen": row.get("first_seen"), "last_seen": row.get("last_seen"),
                    "source_version": row.get("source_version"), "evidence": row.get("evidence"),
                    "summary": row.get("summary"), "evidence_status": row.get("evidence_status"),
                    "delivery": row.get("delivery"), "disposition": disposition,
                    "reference_validity": {"status": "unverified", "reason": reference_reason},
                    "independently_verified": False,
                    "scope": "recorded_issue_not_business_completion"})
                continue
            repair = verified_repair(row)
            if repair:
                result["verified_repairs"].append(repair)
            elif row.get("verification") is not None or row.get("status") == "closed":
                result["verification_gaps"].append({"problem_id": row["id"], "reason": "receipt_not_verified"})
                result["classification_complete"] = False
            if row.get("status") == "closed":
                continue
            total = row.get("occurrences")
            total = total if type(total) is int and total >= 0 else None
            item = {"problem_id": row["id"], "audit_status": row.get("status", "unknown"),
                    "error_category": row.get("error_category"), "occurrences": total,
                    "last_seen": row.get("last_seen"), "reason_groups": [], "unclassified_occurrences": total,
                    "classification_complete": False}
            result["historical_unsettled"].append(item)
            groups = {}
            seen = set()
            try:
                if time.monotonic() > deadline:
                    raise ValueError("query_budget")
                history = connection.execute(
                    "SELECT evidence FROM history WHERE problem=? AND transition IN ('discovered','occurred','reopened') ORDER BY seq LIMIT ?",
                    (row["id"], MAX_EVENTS+1)).fetchall()
                for (event_id,) in history[:MAX_EVENTS]:
                    if time.monotonic() > deadline:
                        raise ValueError("query_budget")
                    if event_id in seen:
                        continue
                    seen.add(event_id)
                    stored = connection.execute("SELECT row FROM processed WHERE id=?", (event_id,)).fetchone()
                    if not stored:
                        continue
                    event = json.loads(stored[0])
                    if not isinstance(event, dict) or event.get("id") != event_id or event.get("fingerprint") != row["id"]:
                        continue
                    code, source = event_reason(event, legacy)
                    group = groups.setdefault(code, {"reason_code": code, "occurrences": 0, "event_ids": [], "sources": []})
                    group["occurrences"] += 1
                    group["event_ids"].append(event_id)
                    if source and source not in group["sources"]:
                        group["sources"].append(source)
                item["classification_complete"] = len(history) <= MAX_EVENTS and len(seen) == len(history)
            except (sqlite3.Error, ValueError, TypeError):
                item["read_status"] = "unavailable_or_budget_exhausted"
            item["reason_groups"] = sorted(groups.values(), key=lambda group: group["reason_code"])
            known = sum(g["occurrences"] for code, g in groups.items() if code != "unknown")
            count = sum(g["occurrences"] for g in groups.values())
            if compact:
                item["reason_groups"] = _compact_reason_groups(item["reason_groups"])
            item["classification_complete"] &= total is not None and count == total == known
            item["unclassified_occurrences"] = max(0, total-known) if total is not None else None
            result["classification_complete"] &= item["classification_complete"]
        if len(rows) > MAX_PROBLEMS:
            result.update(omitted_problems=len(rows)-MAX_PROBLEMS, classification_complete=False)
        if compact:
            if "task_issues" in result:
                slim_issues, issues_total, issues_truncated = _compact_task_issues(result["task_issues"])
                result["task_issues"] = slim_issues
            else:
                issues_total, issues_truncated = 0, False
            result.update(task_issues_total=issues_total, task_issues_truncated=issues_truncated)
        if not result["classification_complete"]:
            result["status"] = "partial"
    finally:
        connection.set_progress_handler(None, 0)
    return result
