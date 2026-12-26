"""Task-local outcome judgments, separate from executed assertion evidence.

The Agent supplies semantic judgments. Sources prove which bytes were referenced,
not that a human approved them or that their meaning has been independently tested.
Storage, identity, CAS and query budgets belong to requirement_evidence.
"""
from __future__ import annotations

from engineering_contract import _sha, _token, relative_path


def _load_sibling(name: str):
    import importlib
    import sys
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name != name or name in sys.modules:
            raise
        from pathlib import Path
        loader = sys.modules.get("sulde.loader") or importlib.import_module("sulde.loader")
        return loader.load_module(Path(__file__).resolve().with_name(f"{name}.py"), name=name)


def reconcile_interactive(root, data, budget):
    """Read a caller's bounded feedback snapshot, not a message queue or goal gate.

    Claims retain their provenance; matching bytes do not authenticate a host or
    prove semantics. No mapping, enrollment, delivery or write is performed here.
    """
    re_mod = _load_sibling("requirement_evidence")
    FrozenReadSet, read_bytes, source_sha256, workspace_key = (
        re_mod.FrozenReadSet, re_mod.read_bytes, re_mod.source_sha256, re_mod.workspace_key)
    if type(data) is not dict or set(data) != {"request_id", "target", "source", "observations"}:
        raise ValueError("invalid interactive feedback snapshot")
    _token(data["request_id"])
    target = data["target"]
    fields = {"workspace_key", "task_id", "task_version", "session_id", "adapter"}
    if type(target) is not dict or set(target) != fields:
        raise ValueError("explicit feedback target required")
    for value in target.values():
        _token(value)
    # Coordinator evidence may live outside the recipient's workspace. Keep its
    # root separate; a caller-declared target is never a native permission claim.
    _sha(target["workspace_key"])
    _ref(data["source"])
    about = {"request_id": data["request_id"], "target": target,
             "feedback_sha256": data["source"]["sha256"]}
    observations = data["observations"]
    if type(observations) is not list or len(observations) > 20:
        raise ValueError("feedback observation limit")
    states = {"transport": {"accepted", "failed", "unknown", "unavailable"},
              "consumption": {"received", "processed", "not_adopted"},
              "review": {"agent_supported", "unverified", "contradicted"}}
    seen, rows, duplicates = {}, [], 0
    with FrozenReadSet(budget) as snapshot:
        def validity(ref):
            _ref(ref)
            try:
                raw = read_bytes(root, ref["path"], budget, max_bytes=1024 * 1024)
                return "current" if source_sha256(root, ref["path"], raw) == ref["sha256"] else "stale"
            except (OSError, ValueError):
                return "unavailable"

        with snapshot.domain("feedback"):
            source_validity = validity(data["source"])
        for row in observations:
            if type(row) is not dict or set(row) != {"id", "kind", "state", "about", "source", "evidence"}:
                raise ValueError("invalid feedback observation")
            key, kind = _token(row["id"]), row["kind"]
            if (type(kind) is not str or kind not in states or type(row["state"]) is not str
                    or row["state"] not in states[kind]):
                raise ValueError("invalid feedback observation state")
            refs = row["evidence"]
            if type(refs) is not list or len(refs) > 5 or kind != "review" and refs:
                raise ValueError("only a review has bounded outcome evidence")
            _ref(row["source"])
            for ref in refs:
                _ref(ref)
            if key in seen:
                if seen[key] != row:
                    raise ValueError("same observation id has conflicting content")
                duplicates += 1
                continue
            seen[key] = row
            value = "identity_mismatch"
            if row["about"] == about:
                with snapshot.domain("observation:" + key):
                    values = [validity(ref) for ref in [row["source"], *refs]]
                value = ("unavailable" if "unavailable" in values else
                         "stale" if "stale" in values else "current")
                if kind == "review" and row["state"] == "agent_supported" and not refs:
                    value = "evidence_missing"
            rows.append({**row, "validity": value})
        read_set = snapshot.finish()
    changed = set(read_set["changed_domains"])
    if "feedback" in changed and source_validity == "current":
        source_validity = "stale"
    for row in rows:
        if "observation:" + row["id"] in changed and row["validity"] == "current":
            row["validity"] = "stale"
    stages = {}
    for kind in states:
        related = [r for r in rows if r["kind"] == kind and r["validity"] != "identity_mismatch"]
        reported = {r["state"] for r in related if r["validity"] == "current"}
        state = ("unknown" if source_validity != "current" or any(r["validity"] != "current" for r in related)
                 else "conflicting" if len(reported) > 1 else next(iter(reported), "unobserved"))
        stages[kind] = {"reported_state": state, "observation_ids": [r["id"] for r in related]}
    review = stages["review"]["reported_state"]
    assessed = (source_validity == "current" and stages["consumption"]["reported_state"] in {"processed", "not_adopted"}
                and review == "agent_supported")
    return {"schema": "sulde-interactive-feedback-view-v1", **about, "source": data["source"],
            "evidence_workspace_key": workspace_key(root),
            "status": "agent_assessed" if assessed else "unverified",
            "source_validity": source_validity, "stages": stages, "observations": rows,
            "duplicates_ignored": duplicates, "read_set": read_set, "coverage": "partial",
            "assessment_basis": "caller_statements_with_revalidated_source_references",
            "scope": "one-feedback-not-task-or-goal-completion",
            "identity_authentication": "not_inferred", "semantic_verification": "not_inferred",
            "next_step": "retain_scoped_assessment" if assessed else "inspect_existing_evidence",
            "execution_started": False, "automatic_retry": False, "business_authority": False,
            "authority_transferred": False, "goal_changed": False, "accepted": False, "persisted": False}


def _text(value):
    if type(value) is not str or not 0 < len(value.strip()) <= 2048:
        raise ValueError("invalid bounded goal text")


def _ref(value):
    if type(value) is not dict or set(value) != {"path", "sha256"}:
        raise ValueError("invalid goal source reference")
    relative_path(value["path"])
    _sha(value["sha256"])


def validate_goals(definition):
    goals = definition.get("goals", [])
    if type(goals) is not list or len(goals) > 20:
        raise ValueError("goal limit")
    known = {r["id"] for r in definition["requirements"]}
    seen = set()
    for goal in goals:
        if type(goal) is not dict or set(goal) != {
                "id", "version", "description", "acceptance", "required", "source", "requirement_ids"}:
            raise ValueError("invalid goal fields")
        key = _token(goal["id"])
        if key in seen or type(goal["required"]) is not bool:
            raise ValueError("duplicate goal or invalid required flag")
        seen.add(key)
        _token(goal["version"])
        _text(goal["description"])
        _text(goal["acceptance"])
        _ref(goal["source"])
        links = goal["requirement_ids"]
        if (type(links) is not list or len(links) > 100
                or any(type(i) is not str for i in links) or len(set(links)) != len(links)
                or not set(links) <= known):
            raise ValueError("invalid goal requirement links")


def validate_feedback(payload):
    common = {"goal_id", "goal_version", "kind", "summary", "source"}
    if type(payload) is not dict or payload.get("kind") not in {"concern", "review"}:
        raise ValueError("invalid goal feedback kind")
    extra = {"origin"} if payload["kind"] == "concern" else {"assessment", "evidence", "resolves", "method_change"}
    optional = {"outcome"} if payload["kind"] == "review" else set()
    if not (common | extra) <= set(payload) or set(payload) - (common | extra | optional):
        raise ValueError("invalid goal feedback fields")
    _token(payload["goal_id"])
    _token(payload["goal_version"])
    _text(payload["summary"])
    _ref(payload["source"])
    if payload["kind"] == "concern":
        if payload["origin"] not in {"user_reported", "agent_observed"}:
            raise ValueError("feedback origin is attribution, not human authority")
        return
    if payload["assessment"] not in {"agent_supported", "unverified"}:
        raise ValueError("goal review cannot assert human acceptance")
    if "outcome" in payload:
        outcome = payload["outcome"]
        if (type(outcome) is not dict or set(outcome) != {"relation", "produced"}
                or type(outcome["relation"]) is not str
                or outcome["relation"] not in {"fulfills", "intermediate", "substitute", "unverified"}):
            raise ValueError("invalid goal outcome comparison")
        _text(outcome["produced"])
    _text(payload["method_change"])
    refs, resolves = payload["evidence"], payload["resolves"]
    if (type(refs) is not list or len(refs) > 5
            or payload["assessment"] == "agent_supported" and not refs):
        raise ValueError("supported goal review requires bounded evidence")
    for ref in refs:
        _ref(ref)
    if type(resolves) is not list or len(resolves) > 100:
        raise ValueError("invalid resolution references")
    for ref in resolves:
        _sha(ref)
    if len(set(resolves)) != len(resolves):
        raise ValueError("duplicate resolution reference")


def validate_record(root, payload, history, budget):
    """Called inside the existing short receipt lock, before publication."""
    re_mod = _load_sibling("requirement_evidence")
    read_bytes, source_sha256 = re_mod.read_bytes, re_mod.source_sha256
    validate_feedback(payload)
    definitions = [r["payload"] for r in history if r["operation"] == "requirements"]
    goal = next((g for g in definitions[-1].get("goals", [])
                 if g["id"] == payload["goal_id"]), None) if definitions else None
    if goal is None or goal["version"] != payload["goal_version"]:
        raise ValueError("feedback needs the current recorded goal version")
    for ref in [goal["source"], payload["source"], *payload.get("evidence", [])]:
        if source_sha256(root, ref["path"], read_bytes(root, ref["path"], budget)) != ref["sha256"]:
            raise ValueError("goal feedback source changed")
    concerns = {r["sha256"] for r in history if r["operation"] == "goal-feedback"
                and r["payload"]["kind"] == "concern" and r["payload"]["goal_id"] == goal["id"]}
    if not set(payload.get("resolves", [])) <= concerns:
        raise ValueError("resolution must reference this task's same-goal concerns")


def project(root, definition, history, budget, snapshot):
    """Return advice only; no goal enrollment means unchanged legacy projection."""
    source_sha256 = _load_sibling("requirement_evidence").source_sha256
    definitions = [r["payload"] for r in history if r["operation"] == "requirements"]
    events = [r for r in history if r["operation"] == "goal-feedback"]
    enrolled = any(d.get("goals") for d in definitions)
    if not definition.get("goals") and not enrolled and not events:
        return None
    if enrolled and definition.get("goals", []) != definitions[-1].get("goals", []):
        raise ValueError("goal query requires the latest recorded goal definition")
    for row in events:
        validate_feedback(row["payload"])

    def current(ref, goal_id):
        try:
            raw = snapshot.read(root, ref["path"], "goal:" + goal_id)
            return source_sha256(root, ref["path"], raw) == ref["sha256"]
        except (OSError, ValueError):
            return False

    results, current_ids = [], set()
    for goal in definition.get("goals", []):
        key = goal["id"]
        current_ids.add(key)
        related = [r for r in events if r["payload"]["goal_id"] == key]
        concerns = [r for r in related if r["payload"]["kind"] == "concern"]
        reviews = [r for r in related if r["payload"]["kind"] == "review"]
        review = reviews[-1] if reviews else None
        refs = [goal["source"]]
        valid = current(goal["source"], key)
        if review:
            payload = review["payload"]
            refs += [payload["source"], *payload["evidence"]]
            valid = all([valid, *[current(ref, key) for ref in refs[1:]]])
            valid = valid and payload["goal_version"] == goal["version"]
        # Explicit comparison is caller judgment, not a keyword classifier.
        # A later legacy review cannot silently erase a same-version comparison.
        comparisons = [r for r in reviews if "outcome" in r["payload"]
                       and r["payload"]["goal_version"] == goal["version"]]
        comparison = comparisons[-1] if comparisons else None
        if comparison and comparison is not review:
            prior_refs = [comparison["payload"]["source"], *comparison["payload"]["evidence"]]
            refs += prior_refs
            valid = all([valid, *[current(ref, key) for ref in prior_refs]])
        relation = review["payload"].get("outcome", {}).get("relation") if review else None
        supported = bool(review and valid and review["payload"]["assessment"] == "agent_supported"
                         and (relation == "fulfills" or comparison is None))
        resolved = set(review["payload"]["resolves"]) if supported else set()
        pending = [r["sha256"] for r in concerns if r["sha256"] not in resolved]
        previous_relation = comparison["payload"]["outcome"]["relation"] if comparison else None
        results.append({**goal, "status": "needs_revision" if pending or valid and previous_relation == "substitute"
                        else "agent_assessed" if supported else "unverified",
                        "pending_feedback": pending, "review_sha256": review["sha256"] if review else None,
                        "review": review["payload"] if review else None,
                        "concerns": [{"receipt_sha256": r["sha256"], **r["payload"]} for r in concerns],
                        "source_current": valid, "sources": refs,
                        **({"outcome_comparison": {**comparison["payload"]["outcome"],
                            "review_sha256": comparison["sha256"], "source_current": valid}}
                           if comparison else {})})
    # Omission is not an explicit disposition of previously recorded feedback.
    unmatched = [r["sha256"] for r in events if r["payload"]["kind"] == "concern"
                 and r["payload"]["goal_id"] not in current_ids]
    result = {"schema": "sulde-goal-alignment-v1", "goals": results,
            "unmatched_feedback": unmatched, "assessment_basis": "agent_statement_with_source_references",
            "semantic_verification": "not_inferred", "human_acceptance": "not_inferred",
            "business_authority": False}
    summarize(result)
    return result


def summarize(alignment):
    required = [g for g in alignment["goals"] if g["required"]]
    alignment["status"] = (
        "needs_revision" if alignment["unmatched_feedback"]
        or any(g["pending_feedback"] or g["status"] == "needs_revision" for g in required)
        else "not_required" if alignment["goals"] and not required
        else "agent_assessed" if required and all(g["status"] == "agent_assessed" for g in required)
        else "unverified")
    alignment["remaining"] = [g["id"] for g in required if g["status"] != "agent_assessed"]


def retract(alignment, changed=None):
    """Called after the common read set rechecks both goals and test inputs."""
    for goal in alignment["goals"]:
        if changed is None or "goal:" + goal["id"] in changed:
            goal.update(status="unverified", source_current=False)
            if "outcome_comparison" in goal:
                goal["outcome_comparison"]["source_current"] = False
            goal["pending_feedback"] = [r["receipt_sha256"] for r in goal["concerns"]]
    summarize(alignment)
