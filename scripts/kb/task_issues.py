"""Task-scoped problem facts in the existing LIFE store; never execution authority.

Delivery, reported handling and source-backed Agent assessment are separate facts.
This module never runs a verifier, changes permissions or retries a business action.
"""
from __future__ import annotations

from contextlib import closing, ExitStack
from datetime import datetime, timezone
import base64
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import stat
import time

from engineering_contract import canonical_bytes, digest, relative_path


def _load_sibling(name: str):
    import importlib
    import sys
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name != name or name in sys.modules:
            raise
        loader = sys.modules.get("sulde.loader") or importlib.import_module("sulde.loader")
        return loader.load_module(Path(__file__).resolve().with_name(f"{name}.py"), name=name)

SCHEMA = "sulde-task-issue-v1"
VIEW_SCHEMA = "sulde-task-issues-v1"
KINDS = {"execution_failure", "outcome_violation", "verification_gap", "observation_failure"}
ORIGINS = {"unclassified", "baseline_defect", "candidate_regression", "newly_observed", "fixture", "environment", "expected_failure", "unknown"}
DELIVERY = {"accepted", "unknown", "failed", "received"}
TRANSPORTS = {"runtime_stdout", "managed_stdin", "process_stderr", "caller_return", "caller_reported"}
MAX_ROW = 32768
MAX_ISSUES = 32
MAX_SCAN = 64
_HEX = re.compile(r"^[a-f0-9]{64}$")
_LABEL = re.compile(r"^[A-Za-z0-9_.:@#+-]{1,160}$")
_PRIVATE = re.compile(r"(?<![A-Za-z0-9_.-])(?:/[A-Za-z0-9_.@+~ -]+)+|[A-Za-z]:[\\/][^\s]+")
_SECRET = re.compile(r"(?i)\b(?:api[_-]?key|access[_-]?token|authorization|password|secret)\b[\"']?\s*[:=]\s*[\"']?[^\s,;\"']+")
_TARGET = {"adapter", "workspace_key", "session_key", "task_key", "task_version_key", "run_key"}


class IssueError(ValueError):
    pass


def _hash(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _label(value):
    if not isinstance(value, str) or not _LABEL.fullmatch(value):
        raise IssueError("invalid_opaque_label")
    return value


def _summary(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 4000:
        raise IssueError("invalid_bounded_summary")
    value = re.sub(r"[\x00-\x1f\x7f]+", " ", value)
    return _PRIVATE.sub("<private-path>", _SECRET.sub("<redacted-secret>", value))[:1000]


def make_target(*, adapter, workspace_key, session_id, task_id="", task_version="", run_id=""):
    """Bind declared/observed caller identity; a hash is not authentication.

An adapter must derive the IDs from its actual caller. Session-only observations
are not task completion evidence. Missing sessions are stored with target=None.
"""
    _label(adapter)
    if not isinstance(workspace_key, str) or not _HEX.fullmatch(workspace_key):
        raise IssueError("invalid_workspace_key")
    if not isinstance(session_id, str) or not session_id or len(session_id) > 1000:
        raise IssueError("session_identity_required")
    if any(not isinstance(v, str) or len(v) > 1000 for v in (task_id, task_version, run_id)):
        raise IssueError("invalid_caller_identity")
    if bool(task_id) != bool(task_version):
        raise IssueError("task_and_version_required_together")
    return {"adapter": adapter, "workspace_key": workspace_key,
            "session_key": _hash(session_id), "task_key": _hash(task_id) if task_id else None,
            "task_version_key": _hash(task_version) if task_version else None,
            "run_key": _hash(run_id) if run_id else None}


def _target(value):
    if value is None:
        return None
    if type(value) is not dict or set(value) != _TARGET:
        raise IssueError("invalid_target")
    _label(value["adapter"])
    for key in _TARGET - {"adapter"}:
        part = value[key]
        if part is None and key in {"task_key", "task_version_key", "run_key"}:
            continue
        if not isinstance(part, str) or not _HEX.fullmatch(part):
            raise IssueError("invalid_target_digest")
    if bool(value["task_key"]) != bool(value["task_version_key"]):
        raise IssueError("task_and_version_required_together")
    return dict(value)


def _evidence(value):
    if not isinstance(value, (list, tuple)) or len(value) > 5:
        raise IssueError("invalid_evidence_count")
    result = []
    for item in value:
        if type(item) is not dict or not {"kind", "sha256"} <= set(item) or set(item) - {"kind", "sha256", "path", "record_id", "root_alias"}:
            raise IssueError("invalid_evidence_reference")
        _label(item["kind"])
        if not isinstance(item["sha256"], str) or not _HEX.fullmatch(item["sha256"]):
            raise IssueError("invalid_evidence_digest")
        if "path" in item:
            relative_path(item["path"])
        for key in ("record_id", "root_alias"):
            if key in item:
                _label(item[key])
        result.append(dict(item))
    return result


def _path(home):
    root = Path(home).expanduser().absolute()
    path = root / "life/problems/ledger.sqlite3"
    for current in (root, root / "life", path.parent, path):
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(mode) or (current == path and not stat.S_ISREG(mode)):
            raise IssueError("unsafe_problem_store")
    return path


def _now():
    return datetime.now(timezone.utc).isoformat()


def _check(deadline):
    if time.monotonic() >= deadline:
        raise IssueError("issue_budget_exhausted")


def _row(raw):
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_ROW:
        raise IssueError("invalid_issue_row")
    value = json.loads(raw)
    if (type(value) is not dict or value.get("schema") != SCHEMA
            or value.get("projection_sha256") != digest({k: v for k, v in value.items() if k != "projection_sha256"})):
        raise IssueError("issue_projection_invalid")
    _target(value.get("target"))
    if (value.get("kind") not in KINDS or value.get("origin") not in ORIGINS
            or type(value.get("occurrences")) is not int or value["occurrences"] < 1
            or value.get("status") not in {"open", "closed"}
            or value.get("evidence_status") not in {"observed", "agent_assessed"}
            or value.get("independently_verified") is not False
            or not isinstance(value.get("delivery"), dict)
            or value["delivery"].get("state") not in DELIVERY | {"pending"}):
        raise IssueError("invalid_issue_projection_fields")
    return value


def _prefix(target):
    return "ti-" + digest(target) + "-"


def _mutate(home, *, target, request_id, operation, payload, mutate, deadline=None, event_key=None, resolve=None):
    target = _target(target)
    request_digest = _hash(_label(request_id))
    event_id = event_key or "tie-" + digest(target) + "-" + operation + "-" + request_digest
    material = {"operation": operation, "target": target, "request_id_sha256": request_digest, "payload": payload}
    content_sha = digest(material)
    deadline = deadline if deadline is not None else time.monotonic() + .5
    _check(deadline)
    _path(home)
    connect = _load_sibling("life_health").connect
    try:
        with closing(connect(Path(home))) as conn, conn:
            conn.execute("PRAGMA busy_timeout=50")
            conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            conn.execute("BEGIN IMMEDIATE")
            if resolve is not None:
                previous = resolve(conn, event_id)
                if previous is not None:
                    _check(deadline)
                    return previous
            old = conn.execute("SELECT substr(row,1,?) FROM processed WHERE id=?", (MAX_ROW + 1, event_id)).fetchone()
            if old:
                event = json.loads(old[0])
                stored_material = {k: event.get(k) for k in material}
                if (event.get("schema") != SCHEMA or event.get("event_id") != event_id
                        or stored_material != material or event.get("content_sha256") != digest(stored_material)
                        or event.get("content_sha256") != content_sha):
                    raise IssueError("request_content_conflict")
                receipt = event.get("receipt")
                if (type(receipt) is not dict or event.get("receipt_sha256") != digest(receipt)
                        or receipt.get("event_id") != event_id or receipt.get("persisted") is not True
                        or receipt.get("accepted") is not False or receipt.get("business_authority") is not False):
                    raise IssueError("issue_receipt_invalid")
                original = _row(json.dumps(receipt.get("issue")))
                if original["target"] != target or (operation == "issue" and original["occurrence_id"] != event_id):
                    raise IssueError("issue_receipt_source_mismatch")
                if operation == "issue" and (any(original.get(k) != v for k, v in payload.items())
                        or original["id"] != _prefix(target) + digest([event_id, payload["kind"], payload["invariant"], payload["subject_sha256"]])
                        or original["status"] != "open" or original["disposition"] is not None):
                    raise IssueError("issue_receipt_source_mismatch")
                if operation != "issue" and (original["id"] != payload.get("issue_id")
                        or original["occurrence_id"] != payload.get("occurrence_id")):
                    raise IssueError("issue_receipt_source_mismatch")
                return {**receipt, "status": "replayed"}
            issue, transition = mutate(conn, event_id, request_digest)
            issue = {k: v for k, v in issue.items() if k != "projection_sha256"}
            issue["projection_sha256"] = digest(issue)
            encoded = canonical_bytes(issue, max_bytes=MAX_ROW).decode("utf-8")
            receipt = {"status": "recorded", "event_id": event_id, "issue": issue,
                       "persisted": True, "accepted": False, "business_authority": False}
            event = {"schema": SCHEMA, "event_id": event_id, **material, "content_sha256": content_sha,
                     "receipt": receipt, "receipt_sha256": digest(receipt)}
            _check(deadline)
            conn.execute("INSERT INTO processed VALUES (?,?)", (event_id, canonical_bytes(event, max_bytes=MAX_ROW).decode("utf-8")))
            conn.execute("INSERT OR REPLACE INTO problems VALUES (?,?)", (issue["id"], encoded))
            conn.execute("INSERT INTO history(problem,at,transition,evidence) VALUES (?,?,?,?)", (issue["id"], _now(), transition, event_id))
        return receipt
    except sqlite3.Error as error:
        raise IssueError("issue_store_unavailable") from error


def _issue_payload(kind, invariant, summary, evidence, source_version, origin, subject_sha256):
    if kind not in KINDS or origin not in ORIGINS:
        raise IssueError("invalid_issue_classification")
    _label(invariant)
    if source_version:
        _label(source_version)
    if subject_sha256 is not None and (not isinstance(subject_sha256, str) or not _HEX.fullmatch(subject_sha256)):
        raise IssueError("invalid_subject_digest")
    return {"kind": kind, "invariant": invariant, "summary": _summary(summary),
            "input_summary_sha256": _hash(summary), "subject_sha256": subject_sha256,
            "evidence": _evidence(evidence), "source_version": source_version, "origin": origin}


def _record_occurrence(home, target, request_id, payload, deadline, resolve=None):
    kind, invariant, subject_sha256 = (payload[k] for k in ("kind", "invariant", "subject_sha256"))

    def mutate(conn, event_id, request_digest):
        key = _prefix(target) + digest([event_id, kind, invariant, subject_sha256])
        at = _now()
        row = {"schema": SCHEMA, "id": key, "target": target, **payload,
               "family_id": digest([target, kind, invariant, subject_sha256]) if subject_sha256 else None,
               "first_seen": at, "last_seen": at, "occurrences": 1,
               "occurrence_id": event_id, "last_event": event_id, "status": "open",
               "evidence_status": "observed", "error_category": "task_" + kind,
               "lane_id": digest(target) if target else None, "repair_commit": None, "verification": None,
               "delivery": {"state": "pending", "occurrence_id": event_id}, "disposition": None,
               "evidence_level": "observed_reference_not_semantic_proof", "independently_verified": False}
        return row, "discovered"
    return _mutate(home, target=target, request_id=request_id, operation="issue", payload=payload,
                   mutate=mutate, deadline=deadline, resolve=resolve)


def record_issue(home, *, target=None, request_id, kind, invariant, summary, evidence=(), source_version="", origin="unclassified", subject_sha256=None, deadline=None):
    """Persist an occurrence; duplicates replay, changed content conflicts."""
    payload = _issue_payload(kind, invariant, summary, evidence, source_version, origin, subject_sha256)
    return _record_occurrence(home, _target(target), request_id, payload, deadline)


def _issue_fact(raw, target):
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_ROW:
        raise IssueError("invalid_issue_fact")
    event = json.loads(raw)
    if not isinstance(event, dict) or not isinstance(event.get("receipt"), dict):
        raise IssueError("invalid_issue_fact")
    receipt = event.get("receipt", {})
    original = _row(json.dumps(receipt.get("issue")))
    material = {k: event.get(k) for k in ("operation", "target", "request_id_sha256", "payload")}
    expected = "tie-" + digest(target) + "-issue-" + str(event.get("request_id_sha256"))
    payload = event.get("payload")
    if (event.get("schema") != SCHEMA or event.get("operation") != "issue"
            or event.get("target") != target or original["target"] != target
            or event.get("event_id") != expected or receipt.get("event_id") != expected
            or original["occurrence_id"] != expected
            or event.get("content_sha256") != digest(material)
            or event.get("receipt_sha256") != digest(receipt)
            or receipt.get("persisted") is not True or receipt.get("accepted") is not False
            or receipt.get("business_authority") is not False or not isinstance(payload, dict)
            or any(original.get(k) != v for k, v in payload.items())
            or original["id"] != _prefix(target) + digest([expected, payload["kind"], payload["invariant"], payload["subject_sha256"]])):
        raise IssueError("issue_fact_source_mismatch")
    return event, original


def _observation_sources(conn, target, deadline):
    """Freeze a complete bounded legacy source set; new issues do not fill it."""
    key = "tiv-" + digest(target)
    cached = conn.execute("SELECT substr(row,1,?) FROM processed WHERE id=?", (MAX_ROW + 1, key)).fetchone()
    if cached:
        raw = cached[0]
        if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_ROW:
            raise IssueError("observation_sources_invalid")
        cache = json.loads(raw)
        if (not isinstance(cache, dict) or cache.get("schema") != "sulde-tool-observation-sources-v1"
                or cache.get("id") != key or cache.get("target") != target
                or cache.get("sha256") != digest({k:v for k,v in cache.items() if k != "sha256"})
                or not isinstance(cache.get("sources"), list) or len(cache["sources"]) > MAX_SCAN):
            raise IssueError("observation_sources_invalid")
        sources = []
        for ref in cache["sources"]:
            _check(deadline)
            if not isinstance(ref, dict) or set(ref) != {"event_id", "sha256"}:
                raise IssueError("observation_sources_invalid")
            row = conn.execute("SELECT substr(row,1,?) FROM processed WHERE id=?",
                               (MAX_ROW + 1, ref["event_id"])).fetchone()
            if row is None:
                raise IssueError("observation_source_missing")
            event, _ = _issue_fact(row[0], target)
            if event["event_id"] != ref["event_id"] or digest(event) != ref["sha256"]:
                raise IssueError("observation_sources_invalid")
            sources.append(event)
    else:
        prefix = "tie-" + digest(target) + "-issue-"
        rows = conn.execute("SELECT substr(row,1,?) FROM processed WHERE id>? AND id<? ORDER BY id LIMIT ?",
                            (MAX_ROW + 1, prefix, prefix + "~", MAX_SCAN + 1)).fetchall()
        if len(rows) > MAX_SCAN:
            raise IssueError("legacy_observation_coverage_partial")
        sources = [_issue_fact(raw, target)[0] for raw, in rows]
        cache = {"schema":"sulde-tool-observation-sources-v1", "id":key, "target":target,
                 "sources":[{"event_id":event["event_id"], "sha256":digest(event)} for event in sources]}
    versions = sorted({event["payload"]["source_version"] for event in sources})
    if cached:
        if cache.get("versions") != versions:
            raise IssueError("observation_sources_invalid")
        return versions, None
    cache["versions"] = versions
    cache["sha256"] = digest(cache)
    return versions, cache


def record_tool_failure(home, *, target, event, call, signal, summary, source_version, evidence=(), turn=None, deadline=None):
    """Replay one scoped operation across observer versions; keep its first source."""
    target = _target(target)
    if target is None or not isinstance(call, str) or not 1 <= len(call) <= 1000:
        raise IssueError("observation_identity_required")
    _label(event)
    if (not isinstance(signal, dict) or set(signal) != {"reason", "exit_code"}
            or not isinstance(signal["reason"], str)
            or (signal["exit_code"] is not None and type(signal["exit_code"]) is not int)
            or (turn is not None and (not isinstance(turn, str) or not 1 <= len(turn) <= 1000))):
        raise IssueError("invalid_observation_identity")
    payload = _issue_payload("execution_failure", "tool_result_reported_failure", summary,
                             evidence, source_version, "unclassified", None)
    deadline = deadline if deadline is not None else time.monotonic() + .5
    identity = [target, event, call, signal]
    request = "tool-v2-" + digest([*identity, turn])
    link_id = "tio-" + digest(target) + "-" + digest(request)

    def matches(stored, *, legacy=False):
        left, right = dict(stored), dict(payload)
        left.pop("source_version", None)
        right.pop("source_version", None)
        if legacy:
            # Older native readers hashed the envelope, not the stable fact.
            # The old request already binds call/signal; keep the original ref.
            for value in (left, right):
                value["evidence"] = [{k:v for k,v in ref.items() if k != "sha256"}
                                     for ref in value.get("evidence", [])]
        return left == right

    def replay(conn, original):
        _current(conn, original["id"], target, original["occurrence_id"])
        return {"status": "replayed", "event_id": original["occurrence_id"], "issue": original,
                "persisted": True, "accepted": False, "business_authority": False}

    def resolve(conn, event_id):
        known = conn.execute("SELECT id,substr(row,1,?) FROM processed WHERE id IN (?,?)",
                             (MAX_ROW + 1, event_id, link_id)).fetchall()
        if len(known) > 1:
            raise IssueError("observation_identity_conflict")
        if known:
            key, raw = known[0]
            if key == event_id:
                fact, original = _issue_fact(raw, target)
                if fact["event_id"] != event_id or not matches(fact["payload"]):
                    raise IssueError("observation_content_conflict")
                return replay(conn, original)
            if not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_ROW:
                raise IssueError("observation_link_invalid")
            link = json.loads(raw)
            if (not isinstance(link, dict) or link.get("schema") != "sulde-tool-observation-link-v1"
                    or link.get("id") != link_id or link.get("target") != target
                    or link.get("stable_event_id") != event_id
                    or link.get("sha256") != digest({k:v for k,v in link.items() if k != "sha256"})):
                raise IssueError("observation_link_invalid")
            row = conn.execute("SELECT substr(row,1,?) FROM processed WHERE id=?",
                               (MAX_ROW + 1, link.get("occurrence_id"))).fetchone()
            if row is None:
                raise IssueError("observation_source_missing")
            fact, original = _issue_fact(row[0], target)
            legacy_request = "tool-" + digest([*identity, fact["payload"].get("source_version")])
            if (fact["event_id"] != link.get("occurrence_id")
                    or fact["request_id_sha256"] != _hash(legacy_request)
                    or digest(fact) != link.get("source_event_sha256") or original["id"] != link.get("issue_id")
                    or not matches(fact["payload"], legacy=True)):
                raise IssueError("observation_link_source_mismatch")
            return replay(conn, original)
        versions, cache = _observation_sources(conn, target, deadline)
        found = []
        for version in versions:
            _check(deadline)
            legacy_request = "tool-" + digest([*identity, version])
            legacy_id = "tie-" + digest(target) + "-issue-" + _hash(legacy_request)
            row = conn.execute("SELECT substr(row,1,?) FROM processed WHERE id=?",
                               (MAX_ROW + 1, legacy_id)).fetchone()
            if row is None:
                continue
            raw = row[0]
            fact, original = _issue_fact(raw, target)
            if fact["event_id"] != legacy_id or not matches(fact["payload"], legacy=True):
                raise IssueError("legacy_observation_content_conflict")
            if turn is not None and not any(ref.get("kind") == "native_tool_result" for ref in evidence):
                raise IssueError("legacy_observation_turn_unconfirmed")
            found.append((fact, original))
        if len(found) > 1:
            raise IssueError("legacy_observation_ambiguous")
        if not found:
            if cache is not None:
                conn.execute("INSERT INTO processed VALUES (?,?)",
                             (cache["id"], canonical_bytes(cache, max_bytes=MAX_ROW).decode("utf-8")))
            return None
        fact, original = found[0]
        receipt = replay(conn, original)
        link = {"schema": "sulde-tool-observation-link-v1", "id": link_id, "target": target,
                "stable_event_id": event_id, "issue_id": original["id"],
                "occurrence_id": original["occurrence_id"], "source_version": source_version,
                "source_event_sha256": digest(fact)}
        link["sha256"] = digest(link)
        conn.execute("INSERT INTO processed VALUES (?,?)", (link_id, canonical_bytes(link, max_bytes=MAX_ROW).decode("utf-8")))
        return receipt

    return _record_occurrence(home, target, request, payload, deadline, resolve)


def _current(conn, issue_id, target, occurrence_id):
    if not isinstance(issue_id, str) or not issue_id.startswith(_prefix(target)):
        raise IssueError("issue_target_mismatch")
    raw = conn.execute("SELECT substr(row,1,?) FROM problems WHERE id=?", (MAX_ROW + 1, issue_id)).fetchone()
    if not raw:
        raise IssueError("issue_missing")
    row = _row(raw[0])
    if row["target"] != target:
        raise IssueError("issue_target_mismatch")
    if occurrence_id is not None and row["occurrence_id"] != occurrence_id:
        raise IssueError("stale_issue_occurrence")
    return row


def result_ref(row):
    """Reference the immutable occurrence, excluding mutable delivery/disposition."""
    row = _row(json.dumps(row))
    fields = {k: row[k] for k in ("id", "occurrence_id", "target", "source_version", "kind",
                                  "invariant", "subject_sha256", "input_summary_sha256", "evidence", "origin")}
    return {"schema": "sulde-issue-result-ref-v1", "issue_id": row["id"],
            "occurrence_id": row["occurrence_id"], "target": row["target"],
            "source_version": row["source_version"], "observation_sha256": digest(fields)}


def validate_result_ref(ref, *, binding=None):
    if (type(ref) is not dict or set(ref) != {"schema", "issue_id", "occurrence_id", "target", "source_version", "observation_sha256"}
            or ref.get("schema") != "sulde-issue-result-ref-v1"):
        raise IssueError("invalid_issue_result_ref")
    target = _target(ref["target"])
    if target is None or not target["task_key"]:
        raise IssueError("task_result_identity_required")
    if (not isinstance(ref["issue_id"], str) or not ref["issue_id"].startswith(_prefix(target))
            or not isinstance(ref["occurrence_id"], str) or not ref["occurrence_id"].startswith("tie-" + digest(target) + "-issue-")
            or not isinstance(ref["observation_sha256"], str) or not _HEX.fullmatch(ref["observation_sha256"])):
        raise IssueError("invalid_issue_result_identity")
    if ref["source_version"]:
        _label(ref["source_version"])
    if binding is not None:
        _load_sibling("requirement_evidence").identity(binding)
        if (target["workspace_key"] != binding["workspace_key"] or target["adapter"] != binding["adapter"]
                or target["task_key"] != _hash(binding["task_id"])
                or target["task_version_key"] != _hash(binding["task_version"])):
            raise IssueError("issue_result_task_mismatch")
    return ref


def project_results(view, requirements):
    """Join reader-validated cases to exact occurrences, leaving original facts intact.

    Supported means case-backed within declared requirements, not an independent
    human review or semantic acceptance. Another session needs its own exact
    issue reference; project/task similarity never supplies that association.
    """
    REQUIREMENT_SCHEMA = _load_sibling("requirement_evidence").SCHEMA
    if requirements.get("schema") != REQUIREMENT_SCHEMA:
        raise IssueError("invalid_requirement_result_view")
    target = _target(view.get("target"))
    binding = requirements["binding"]
    candidates = []
    for clause in requirements["requirements"]:
        for ref in clause.get("issue_refs", []):
            validate_result_ref(ref, binding=binding)
            if ref["target"] == target:
                candidates.append((clause, ref))
    results = []
    for row in view.get("issues", []):
        current = result_ref(row)
        links = []
        for clause, ref in candidates:
            if ref["issue_id"] != row["id"]:
                continue
            assessment = clause["assessment"] if ref == current else "stale"
            # A declaration/green clause without observed case assertions is
            # never an independent result link, even in a malformed projection.
            cases = [o for o in clause.get("observations", []) if o.get("validity") == "current"
                     and o.get("scope_matched") is True and o.get("assertions")
                     and o.get("evidence_sha256") not in clause.get("superseded", [])]
            if assessment == "supported" and not cases:
                assessment = "unverified"
            if assessment == "unverified" and any(o.get("validity") == "stale"
                    and o.get("evidence_sha256") not in clause.get("superseded", []) for o in clause.get("observations", [])):
                assessment = "stale"
            links.append({"requirement_id": clause["id"], "requirement_version": clause["version"],
                          "assessment": assessment,
                          "cases": [{"run_id": o["run_id"], "case_id": o["case_id"],
                                     "evidence_sha256": o["evidence_sha256"], "outcome": o["outcome"]} for o in cases]})
        states = {link["assessment"] for link in links}
        assessment = ("contradicted" if states & {"conflicting", "contradicted"}
                      else "supported" if states == {"supported"} else "stale" if "stale" in states else "unverified")
        results.append({"issue_id": row["id"], "occurrence_id": row["occurrence_id"],
                        "assessment": assessment, "links": links})
    return {"schema": "sulde-issue-results-v1", "results": results,
            "source_sha256": digest(requirements), "coverage": view.get("coverage", "unknown"),
            "evidence_level": "source_checked_declared_case_assertion",
            "semantic_verification": "not_inferred", "independently_verified": False,
            "accepted": False, "business_authority": False}


def _boundary_event(target, issue_id, occurrence_id, boundary_key, transport_scope):
    if (target is None or not isinstance(issue_id, str) or not issue_id.startswith(_prefix(target))
            or not isinstance(occurrence_id, str) or not occurrence_id.startswith("tie-" + digest(target) + "-issue-")
            or not isinstance(boundary_key, str) or not _HEX.fullmatch(boundary_key)
            or transport_scope not in TRANSPORTS):
        raise IssueError("invalid_delivery_boundary")
    return "tib-" + digest(target) + "-" + digest([issue_id, occurrence_id, boundary_key, transport_scope])


def record_delivery(home, *, target, issue_id, request_id, state, occurrence_id, transport_scope="caller_reported", boundary_key=None, deadline=None):
    target = _target(target)
    if target is None or state not in DELIVERY or not occurrence_id or transport_scope not in TRANSPORTS:
        raise IssueError("invalid_delivery")
    payload = {"issue_id": issue_id, "occurrence_id": occurrence_id, "state": state, "transport_scope": transport_scope}
    event_key = None
    if boundary_key is not None:
        event_key = _boundary_event(target, issue_id, occurrence_id, boundary_key, transport_scope)
        payload["boundary_key"] = boundary_key

    def mutate(conn, event_id, request_digest):
        row = _current(conn, issue_id, target, occurrence_id)
        previous = row["delivery"]
        # A later weaker sender observation cannot erase an actual received fact.
        if previous["state"] != "received":
            row["delivery"] = {"state": state, "occurrence_id": row["occurrence_id"],
                               "request_id_sha256": request_digest, "at": _now(), "event_id": event_id,
                               "transport_scope": transport_scope}
            if boundary_key is not None:
                row["delivery"]["boundary_key"] = boundary_key
        return row, "delivery_" + state
    return _mutate(home, target=target, request_id=request_id, operation="delivery", payload=payload, mutate=mutate, deadline=deadline, event_key=event_key)


def _delivery_fact(conn, *, target, issue_id, occurrence_id, boundary_key, transport_scope):
    key = _boundary_event(target, issue_id, occurrence_id, boundary_key, transport_scope)
    raw = conn.execute("SELECT substr(row,1,?) FROM processed WHERE id=?", (MAX_ROW + 1, key)).fetchone()
    if raw is None:
        return None
    if not isinstance(raw[0], str) or len(raw[0].encode("utf-8")) > MAX_ROW:
        raise IssueError("invalid_delivery_fact")
    event = json.loads(raw[0])
    material = {k: event.get(k) for k in ("operation", "target", "request_id_sha256", "payload")}
    payload = event.get("payload")
    receipt = event.get("receipt")
    expected = {"issue_id": issue_id, "occurrence_id": occurrence_id,
                "boundary_key": boundary_key, "transport_scope": transport_scope}
    if (event.get("schema") != SCHEMA or event.get("event_id") != key
            or event.get("operation") != "delivery" or event.get("target") != target
            or type(payload) is not dict or set(payload) != set(expected) | {"state"}
            or any(payload.get(k) != value for k, value in expected.items())
            or payload.get("state") not in DELIVERY
            or event.get("content_sha256") != digest(material)
            or type(receipt) is not dict or receipt.get("event_id") != key
            or receipt.get("persisted") is not True or receipt.get("accepted") is not False
            or receipt.get("business_authority") is not False
            or event.get("receipt_sha256") != digest(receipt)):
        raise IssueError("delivery_fact_source_mismatch")
    row = _row(json.dumps(receipt.get("issue")))
    if row["target"] != target or row["id"] != issue_id or row["occurrence_id"] != occurrence_id:
        raise IssueError("delivery_fact_source_mismatch")
    delivered = row["delivery"]
    if (not isinstance(event.get("request_id_sha256"), str) or not _HEX.fullmatch(event["request_id_sha256"])
            or (delivered["state"] != "received" and (
                delivered.get("event_id") != key or delivered.get("request_id_sha256") != event["request_id_sha256"]
                or any(delivered.get(k) != payload[k] for k in ("occurrence_id", "state", "transport_scope", "boundary_key"))))):
        raise IssueError("delivery_fact_source_mismatch")
    return {**payload, "event_id": key, "request_id_sha256": event["request_id_sha256"]}


def lookup_delivery(home, *, target, issue_id, occurrence_id, boundary_key, transport_scope, deadline=None):
    """Point-read an immutable boundary receipt; uncertainty is not resend permission."""
    target = _target(target)
    _boundary_event(target, issue_id, occurrence_id, boundary_key, transport_scope)
    result = {"status": "unobserved", "delivery": None, "persisted": False, "business_authority": False}
    deadline = deadline if deadline is not None else time.monotonic() + .1
    try:
        path = _path(home)
        if not path.exists():
            return result
        _check(deadline)
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.05)) as conn:
            conn.execute("PRAGMA query_only=ON")
            conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            fact = _delivery_fact(conn, target=target, issue_id=issue_id, occurrence_id=occurrence_id,
                                  boundary_key=boundary_key, transport_scope=transport_scope)
        _check(deadline)
        return {**result, "status": "observed" if fact else "unobserved", "delivery": fact}
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
        return {**result, "status": "unavailable"}


def record_disposition(home, *, target, issue_id, request_id, occurrence_id, state, summary,
                       assessment="unverified", evidence=(), root=None, deadline=None):
    """Handling is a report; a current referenced review is only agent_assessed.

The evidence reader proves bytes and task scope, not what the model understood.
There is intentionally no caller-supplied verified or accepted flag.
"""
    target = _target(target)
    if target is None or state not in {"processed", "not_adopted", "reviewed"} or not occurrence_id:
        raise IssueError("invalid_disposition")
    if assessment not in {"unverified", "agent_supported", "contradicted"} or (state != "reviewed" and assessment != "unverified"):
        raise IssueError("invalid_issue_assessment")
    refs = _evidence(evidence)
    deadline = deadline if deadline is not None else time.monotonic() + .5
    payload = {"issue_id": issue_id, "occurrence_id": occurrence_id, "state": state,
               "summary": _summary(summary), "assessment": assessment, "evidence": refs}
    with ExitStack() as stack:
        readset = None
        if assessment == "agent_supported":
            if root is None or not refs or any("path" not in ref for ref in refs):
                raise IssueError("current_evidence_required")
            EvaluationBudget = _load_sibling("engineering_contract").EvaluationBudget
            re_mod = _load_sibling("requirement_evidence")
            FrozenReadSet, read_bytes, workspace_key = re_mod.FrozenReadSet, re_mod.read_bytes, re_mod.workspace_key
            if workspace_key(Path(root)) != target["workspace_key"]:
                raise IssueError("evidence_workspace_mismatch")
            readset = stack.enter_context(FrozenReadSet(EvaluationBudget(deadline)))
            for ref in refs:
                raw = read_bytes(Path(root), ref["path"], readset.budget, max_bytes=1024 * 1024)
                if hashlib.sha256(raw).hexdigest() != ref["sha256"]:
                    raise IssueError("evidence_changed")

        def mutate(conn, event_id, request_digest):
            row = _current(conn, issue_id, target, occurrence_id)
            if readset is not None and readset.finish()["changed_domains"]:
                raise IssueError("evidence_changed_during_review")
            row["disposition"] = {**payload, "at": _now(), "event_id": event_id,
                                  "evidence_level": "references_checked_agent_judgment" if assessment == "agent_supported" else "self_report"}
            row["status"] = "closed" if assessment == "agent_supported" else "open"
            row["evidence_status"] = "agent_assessed" if assessment == "agent_supported" else "observed"
            return row, "disposition_" + state
        return _mutate(home, target=target, request_id=request_id, operation="disposition", payload=payload, mutate=mutate, deadline=deadline)


def _review_validity(rows, target, root, deadline):
    """Readback freshness is separate from the historical Agent disposition."""
    closed = [row for row in rows if row["status"] == "closed"]
    if not closed:
        return []
    if root is None:
        return [{"issue_id": row["id"], "validity": "unverified"} for row in closed]
    EvaluationBudget = _load_sibling("engineering_contract").EvaluationBudget
    re_mod = _load_sibling("requirement_evidence")
    FrozenReadSet, read_bytes, workspace_key = re_mod.FrozenReadSet, re_mod.read_bytes, re_mod.workspace_key
    if workspace_key(Path(root)) != target["workspace_key"]:
        raise IssueError("evidence_workspace_mismatch")
    result = []
    with FrozenReadSet(EvaluationBudget(deadline)) as snapshot:
        for row in closed:
            state = "current"
            refs = (row.get("disposition") or {}).get("evidence", [])
            if not refs:
                state = "unverified"
            with snapshot.domain(row["id"]):
                for ref in refs:
                    try:
                        raw = read_bytes(Path(root), ref["path"], snapshot.budget, max_bytes=1024 * 1024)
                        if hashlib.sha256(raw).hexdigest() != ref["sha256"]:
                            state = "stale"
                    except (OSError, ValueError, KeyError):
                        state = "unavailable"
            result.append({"issue_id": row["id"], "validity": state})
        drift = snapshot.finish()["changed_domains"]
        for item in result:
            if item["issue_id"] in drift:
                item["validity"] = "stale"
    return result


def _snapshot(path, target, deadline, after, notification):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.05)) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        # Bound raw work, not just returned matches. Selection must use current
        # evidence, which cannot be inferred from historical SQL status alone.
        def issue_key(raw):
            _check(deadline)
            return _issue_fact(raw, target)[1]["id"]
        conn.create_function("task_issue_key", 1, issue_key)
        prefix = "tie-" + digest(target) + "-issue-"
        raw = conn.execute("SELECT e.id,substr(p.row,1,?) FROM processed e LEFT JOIN problems p ON p.id=task_issue_key(e.row) "
                           "WHERE e.id>? AND e.id<? ORDER BY e.id LIMIT ?",
                           (MAX_ROW + 1, after or prefix, prefix + "~", MAX_SCAN + 1)).fetchall()
        deliveries = {}
        if notification:
            for _, encoded in raw[:MAX_SCAN]:
                _check(deadline)
                row = _row(encoded)
                deliveries[row["id"]] = _delivery_fact(conn, target=target, issue_id=row["id"],
                    occurrence_id=row["occurrence_id"], **notification)
        return raw, deliveries


def _cursor(value, *, target, selection, after=None):
    """A read position is recipient/filter-bound, not an authorization token."""
    binding = {"version": 1, "target_sha256": digest(target), "selection_sha256": digest(selection)}
    if value is None and after is not None:
        return base64.urlsafe_b64encode(canonical_bytes({**binding, "after": after})).decode("ascii")
    if value is None:
        return None
    try:
        if not isinstance(value, str) or len(value) > 1200:
            raise ValueError()
        item = json.loads(base64.b64decode(value, altchars=b"-_", validate=True))
        prefix = "tie-" + digest(target) + "-issue-"
        if (type(item) is not dict or set(item) != set(binding) | {"after"}
                or any(item.get(k) != v for k, v in binding.items())
                or not isinstance(item["after"], str) or not item["after"].startswith(prefix)
                or not _HEX.fullmatch(item["after"][len(prefix):])):
            raise ValueError()
        return item["after"]
    except (ValueError, TypeError, KeyError):
        raise IssueError("invalid_issue_cursor") from None


def query_issues(home, *, target, limit=20, deadline=None, root=None, open_only=False, cursor=None, notification=None):
    """Indexed exact-recipient query. Missing stores stay missing; no write locks."""
    target = _target(target)
    if type(limit) is not int or not 1 <= limit <= MAX_ISSUES:
        raise IssueError("invalid_issue_limit")
    if type(open_only) is not bool:
        raise IssueError("invalid_issue_filter")
    if notification is not None and (type(notification) is not dict or set(notification) != {"boundary_key", "transport_scope"}
            or not isinstance(notification["boundary_key"], str) or not _HEX.fullmatch(notification["boundary_key"])
            or notification["transport_scope"] not in TRANSPORTS):
        raise IssueError("invalid_notification_filter")
    selection = {"open_only": open_only, "notification": notification, "evidence_readback": root is not None}
    after = _cursor(cursor, target=target, selection=selection)
    result = {"schema": VIEW_SCHEMA, "status": "unknown", "target": target, "issues": [],
              "unresolved": None, "unverified": None, "coverage": "unknown", "persisted": False,
              "business_authority": False, "accepted": False, "independently_verified": False,
              "reviews": [], "review_coverage": "unknown", "effective": [],
              "selection": "notification" if notification else "open" if open_only else "all",
              "next_cursor": None, "page_coverage": "unknown", "scanned": 0,
              "pagination_consistency": "live_pages_not_atomic_snapshot"}
    if target is None:
        return {**result, "reason": "recipient_identity_missing"}
    deadline = deadline if deadline is not None else time.monotonic() + .1
    try:
        path = _path(home)
        if not path.exists():
            return {**result, "status": "unobserved", "reason": "no_problem_store"}
        _check(deadline)
        raw, deliveries = _snapshot(path, target, deadline, after, notification)
        batch = []
        for _, encoded in raw[:MAX_SCAN]:
            if not isinstance(encoded, str):
                raise IssueError("issue_projection_missing")
            batch.append(_row(encoded))
        if any(row["target"] != target for row in batch):
            raise IssueError("issue_target_mismatch")
        current_reviews = _review_validity(batch, target, root, deadline)
        validity = {r["issue_id"]: r["validity"] for r in current_reviews}
        rows, effective, total_bytes, scanned = [], [], 0, 0
        position = after
        for (event_id, encoded), row in zip(raw, batch):
            state = ("unresolved" if row["status"] != "closed" or validity.get(row["id"]) in {"stale", "unavailable"}
                     else "unverified" if validity.get(row["id"]) != "current" else "agent_assessed")
            selected = not (open_only or notification) or state != "agent_assessed"
            if notification:
                previous = row["delivery"]
                selected = selected and deliveries[row["id"]] is None and not (
                    previous.get("occurrence_id") == row["occurrence_id"] and previous.get("state") in {"unknown", "received"})
            size = len(encoded.encode("utf-8"))
            if selected and (len(rows) == limit or total_bytes + size > 48000):
                break
            position = event_id
            scanned += 1
            if selected:
                rows.append(row)
                effective.append({"issue_id": row["id"], "status": state})
                total_bytes += size
        if _snapshot(path, target, deadline, after, notification) != (raw, deliveries):
            raise IssueError("issues_changed_during_read")
        _check(deadline)
        more = scanned < len(raw)
        next_cursor = _cursor(None, target=target, selection=selection, after=position) if more and position else None
        selected_ids = {row["id"] for row in rows}
        reviews = [r for r in current_reviews if r["issue_id"] in selected_ids]
        return {**result, "status": "observed", "issues": rows,
                "unresolved": sum(r["status"] == "unresolved" for r in effective),
                "unverified": sum(r["status"] == "unverified" for r in effective), "effective": effective,
                "unresolved_scope": "returned_issues", "reviews": reviews,
                "review_coverage": "current" if all(r["validity"] == "current" for r in reviews) else "unverified",
                "coverage": "partial" if more or after is not None else "complete",
                "page_coverage": "partial" if more else "complete", "next_cursor": next_cursor, "scanned": scanned,
                "scope": "task" if target["task_key"] else "session_only_not_task_completion"}
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
        return {**result, "status": "unavailable", "reason": "issue_observation_unavailable"}


def closeout(view):
    """An issue projection never supplies overall task success or acceptance."""
    unresolved = view.get("unresolved")
    status = ("incomplete" if unresolved else "agent_assessed" if view.get("issues") else "unverified")
    if view.get("coverage") != "complete" or view.get("scope") != "task" or view.get("review_coverage") != "current" or view.get("selection") == "notification":
        status = "incomplete" if unresolved else "unverified"
    return {"schema": "sulde-task-issue-closeout-v1", "status": status,
            "scope": "recorded_task_issues_only", "issues": view,
            "accepted": False, "business_authority": False,
            "semantic_verification": "not_inferred", "task_completion": "not_inferred"}


def compose_closeout(outcome, view):
    """Retain clause status while exposing matching unresolved outcome concerns."""
    status = outcome.get("status", "unverified")
    linked = {r["issue_id"] for r in view.get("independent_results", {}).get("results", [])
              if r["assessment"] == "supported"}
    unresolved = [r for r in view.get("effective", []) if r["status"] == "unresolved" and r["issue_id"] not in linked]
    if unresolved or view.get("unresolved") and not view.get("effective"):
        status = "incomplete"
    elif (view.get("coverage") != "complete" or view.get("scope") != "task" or view.get("review_coverage") != "current" or view.get("selection") == "notification") and status in {"complete", "candidate-awaiting-independent-review"}:
        status = "unverified"
    return {**outcome, "status": status, "without_issue_assessment": outcome.get("status"),
            "runtime_issues": view, "accepted": False, "business_authority": False}


def entry(action, operation, params, *, root, budget):
    """Shared CLI/MCP adapter, no independent home or sender from client input."""
    kb_home = _load_sibling("sulde_paths").kb_home
    re_mod = _load_sibling("requirement_evidence")
    workspace_key = re_mod.workspace_key
    supplied = dict(params)
    target = _target(supplied.pop("target", None))
    if target is not None and target["workspace_key"] != workspace_key(Path(root)):
        raise IssueError("issue_workspace_mismatch")
    home = kb_home()
    if action == "query":
        binding = supplied.pop("binding", None)
        if set(supplied) - {"limit", "open_only", "cursor", "notification"}:
            raise IssueError("unknown_issue_query_fields")
        view = query_issues(home, target=target, deadline=budget.deadline, root=root, **supplied)
        if binding is not None:
            receipts, project = re_mod.receipts, re_mod.project
            if (target is None or target["task_key"] != _hash(binding["task_id"])
                    or target["task_version_key"] != _hash(binding["task_version"])
                    or target["adapter"] != binding["adapter"]):
                raise IssueError("issue_result_task_mismatch")
            history = receipts(root, binding, budget)
            definition = next((r["payload"] for r in reversed(history) if r["operation"] == "requirements"), None)
            if definition is not None:
                requirements = project(root, definition, budget, history=history)
                if query_issues(home, target=target, deadline=budget.deadline, root=root, **supplied) != view:
                    raise IssueError("issues_changed_during_result_read")
                view["independent_results"] = project_results(view, requirements)
        return view
    if operation == "issue-disposition":
        return record_disposition(home, target=target, root=root, deadline=budget.deadline, **supplied)
    if operation == "issue-delivery":
        return record_delivery(home, target=target, deadline=budget.deadline, **supplied)
    return record_issue(home, target=target, deadline=budget.deadline, **supplied)
