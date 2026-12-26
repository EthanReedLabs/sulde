"""Pure, non-authorizing closeout and explicit successor preparation."""
from __future__ import annotations

from engineering_contract import _sha, _token, canonical_bytes, digest, relative_path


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


def _completion_boundary(view: dict) -> dict:
    """Expose the scope behind green status, not a second semantic verdict.

    D03 has already validated observations. Do not reread sources, parse a final
    message, or infer an unrecorded user goal from test names here.
    """
    requirements = []
    for clause in view["requirements"]:
        cases = {}
        for observed in clause.get("observations", []):
            if (observed["validity"] != "current"
                    or observed["evidence_sha256"] in clause.get("superseded", [])):
                continue
            key = (observed["evidence_sha256"], observed["case_id"], observed["outcome"], observed.get("result_check", ""))
            cases[key] = {"evidence_sha256": key[0], "case_id": key[1],
                          "outcome": observed["outcome"],
                          **({"result_check": observed["result_check"]} if "result_check" in observed else {})}
        requirements.append({"id": clause["id"], "version": clause.get("version"),
            "required": clause["required"], "declared_claim": clause.get("claim"),
            "declared_scope": clause.get("scope"), "assessment": clause["assessment"],
            "observed_cases": [cases[key] for key in sorted(cases)],
            **{k: clause[k] for k in ("result_checks", "result_assessment") if k in clause}})
    return {"status_scope": "declared_requirements_and_recorded_goals",
            "requirements": requirements,
            "goal_assessment": (view.get("goal_alignment") or {}).get("status", "not_assessed"),
            "semantic_verification": "not_inferred", "human_acceptance": "not_inferred"}


def assess(view: dict, *, boundary: str = "scope") -> dict:
    if boundary not in {"scope", "independent-review"} or view.get("schema") != "sulde-requirement-evidence-v1":
        raise ValueError("unsupported closeout input")
    clauses = view["requirements"]
    required = [r for r in clauses if r["required"]]
    remaining = [r["id"] for r in required if r["assessment"] != "supported"]
    conflict = any(r["assessment"] in {"conflicting", "contradicted"} for r in required)
    supported = bool(required) and not remaining
    result = ("candidate-awaiting-independent-review" if supported and boundary == "independent-review"
              else "complete" if supported else "incomplete" if conflict else "unverified")
    outcome = {"schema": "sulde-task-closeout-v1", "status": result, "boundary": boundary,
            "layers": {"provider_execution": "not_inferred", "report_conformity": "not_inferred",
                       "task_scope": "supported" if supported else "unsupported"},
            "remaining": remaining, "optional_remaining": [r["id"] for r in clauses if not r["required"] and r["assessment"] != "supported"],
            "source_sha256": digest(view), "business_authority": False, "accepted": False,
            "completion_boundary": _completion_boundary(view)}
    goals = view.get("goal_alignment")
    if goals is not None:
        outcome.update(requirement_status=result, goal_alignment=goals)
        outcome["layers"]["goal_alignment"] = goals["status"]
        if goals["status"] == "needs_revision":
            outcome["status"] = "incomplete"
        elif goals["status"] not in {"agent_assessed", "not_required"} and result in {"complete", "candidate-awaiting-independent-review"}:
            outcome["status"] = "unverified"
    return outcome


def evaluate_batch(root, samples: list[dict], budget) -> dict:
    """Read existing natural-task facts; no execution, model call or causal score.

    The sample descriptor freezes references, not private prompts or reasoning.
    Independence is attributed to the supplied provenance and remains unauthenticated.
    Missing provenance limits quality while missing usage only limits cost.
    """
    import json
    import math
    re_mod = _load_sibling("requirement_evidence")
    FrozenReadSet, read_bytes, source_sha256, identity, receipts, project = (
        re_mod.FrozenReadSet, re_mod.read_bytes, re_mod.source_sha256, re_mod.identity, re_mod.receipts, re_mod.project)
    ul = _load_sibling("usage_ledger")
    aggregate_usage, merge_report_state, USAGE_METRICS, USAGE_REPORT_SCHEMA = (
        ul.aggregate_usage, ul.merge_report_state, ul.USAGE_METRICS, ul.USAGE_REPORT_SCHEMA)
    _case_key = _load_sibling("verification_plan")._case_key
    if type(samples) is not list or len(samples) > 100:
        raise ValueError("invalid evaluation batch")
    rows, reports, seen, configurations = [], [], {}, set()
    run_metadata = {}

    def read_ref(ref):
        if type(ref) is not dict or set(ref) != {"path", "sha256"}:
            raise ValueError("invalid evaluation reference")
        path, expected = relative_path(ref["path"]), _sha(ref["sha256"])
        raw = read_bytes(root, path, budget)
        if source_sha256(root, path, raw) != expected:
            raise ValueError("evaluation source changed")
        return raw

    with FrozenReadSet(budget) as snapshot:
        for sample in samples:
            allowed = {"schema", "run_id", "case_id", "kind", "binding", "expectation", "independent_expectation",
                       "answers_in_input", "executor_changed_probe", "host", "model", "configuration", "observation", "usage"}
            if (type(sample) is not dict or set(sample) - allowed or sample.get("schema") != "sulde-outcome-sample-v1"):
                raise ValueError("invalid outcome sample")
            run, case = _token(sample["run_id"]), sample["case_id"]
            _case_key(case)
            key = (run, case)
            sha = digest(sample)
            if key in seen:
                if seen[key] != sha:
                    raise ValueError("conflicting duplicate evaluation sample")
                continue
            seen[key] = sha
            metadata = {k: sample.get(k) for k in ("binding", "kind", "host", "model", "configuration", "expectation")}
            if run in run_metadata and run_metadata[run] != metadata:
                raise ValueError("conflicting sample metadata for one run")
            run_metadata[run] = metadata
            if sample.get("kind") not in {"natural", "synthetic"}:
                raise ValueError("invalid sample kind")
            row = {"run_id": run, "case_id": case, "kind": sample["kind"], "source_sha256": sha,
                   "quality": {"state": "unknown", "value": None},
                   "metrics": {k: {"state": "unknown", "value": None} for k in (
                       "chain_omissions", "rework", "closeout_accurate", "adoption", "duration_seconds")},
                   "limitations": [], "validity": "unconfirmed", "provenance": "declared_not_authenticated",
                   "host": sample.get("host"), "model": sample.get("model"), "configuration": sample.get("configuration")}
            for name in ("host", "model", "configuration"):
                if row[name] is not None:
                    _token(row[name])
            with snapshot.group(run + ":" + case):
                try:
                    binding = sample["binding"]
                    identity(binding)
                    expectation = sample["expectation"]
                    read_ref(expectation)
                    if sample.get("answers_in_input") is not False or sample.get("executor_changed_probe") is not False:
                        row["validity"] = "invalid"
                        row["limitations"].append("answer_leak_or_probe_independence_not_established")
                    elif sample.get("independent_expectation") is not True:
                        row["limitations"].append("independent_expectation_not_established")
                    else:
                        history = receipts(root, binding, budget)
                        definition = next((r["payload"] for r in reversed(history) if r["operation"] == "requirements"), None)
                        if definition is None:
                            raise ValueError("sample requirements missing")
                        required = [c for c in definition["requirements"] if c["required"]]
                        if not required or any(c["source"] != expectation for c in required):
                            raise ValueError("sample expectation not bound to requirements")
                        view = project(root, definition, budget, history=history)
                        active = [o for c in view["requirements"] for o in c["observations"]
                                  if o["validity"] == "current" and o["evidence_sha256"] not in c.get("superseded", [])]
                        if (not active or any(o.get("run_id") != run for o in active)
                                or case not in {o["case_id"] for o in active}):
                            raise ValueError("sample run not bound to current cases")
                        status = assess(view)["status"]
                        row.update(validity="current", requirements_sha256=digest(view))
                        if status == "complete":
                            row["quality"] = {"state": "observed", "value": "supported"}
                        elif status == "incomplete":
                            row["quality"] = {"state": "observed", "value": "contradicted"}
                        else:
                            row["limitations"].append("required_outcome_unverified")
                    if sample.get("observation"):
                        observation = json.loads(read_ref(sample["observation"]))
                        if (observation.get("schema") != "sulde-outcome-observation-v1"
                                or observation.get("run_id") != run or observation.get("case_id") != case
                                or observation.get("binding") != binding):
                            raise ValueError("sample observation identity mismatch")
                        for name in row["metrics"]:
                            value = observation.get(name)
                            expected_type = bool if name in {"closeout_accurate", "adoption"} else int if name != "duration_seconds" else (int, float)
                            if value is not None:
                                if (type(value) not in (expected_type if type(expected_type) is tuple else (expected_type,))
                                        or (type(value) is not bool and (value < 0 or not math.isfinite(value)))):
                                    raise ValueError("invalid observed sample metric")
                                row["metrics"][name] = {"state": "reported", "value": value,
                                                       "evidence_sha256": sample["observation"]["sha256"]}
                except (OSError, ValueError, TypeError, KeyError):
                    row.update(validity="invalid" if row["validity"] == "invalid" else "unconfirmed",
                               quality={"state": "unknown", "value": None})
                    row["limitations"].append("sample_sources_unavailable_stale_or_unbound")
                report = None
                try:
                    if sample.get("usage"):
                        report = json.loads(read_ref(sample["usage"]))
                        if report.get("schema") != USAGE_REPORT_SCHEMA or report.get("run_id") != run:
                            raise ValueError("usage run mismatch")
                        for name in USAGE_METRICS:
                            metric = report.get("metrics", {}).get(name, {"state": "unknown", "value": None})
                            state, value = metric["state"], metric["value"]
                            if (state not in {"complete", "lower_bound", "unknown"}
                                    or (value is not None and (type(value) is not int or value < 0))
                                    or (state == "unknown") != (value is None)):
                                raise ValueError("invalid sample usage")
                        report = {"schema": USAGE_REPORT_SCHEMA, "run_id": run,
                                  "metrics": {k: report.get("metrics", {}).get(k, {"state": "unknown", "value": None}) for k in USAGE_METRICS}}
                        report["state"] = merge_report_state(*(m["state"] for m in report["metrics"].values()))
                        if any(r["run_id"] == run and r != report for r in reports):
                            raise ValueError("conflicting usage for one run")
                        reports.append(report)
                except (OSError, ValueError, TypeError, KeyError):
                    report = None
                    row["limitations"].append("usage_unavailable_stale_or_conflicting")
                row["usage"] = report or {"schema": USAGE_REPORT_SCHEMA, "run_id": run, "state": "unknown",
                    "metrics": {k: {"state": "unknown", "value": None} for k in USAGE_METRICS}}
            rows.append(row)
        changed = snapshot.finish()["changed_domains"]
    for row in rows:
        if row["run_id"] + ":" + row["case_id"] in changed:
            row.update(validity="stale", quality={"state": "unknown", "value": None})
            row["usage"] = {"schema": USAGE_REPORT_SCHEMA, "run_id": row["run_id"], "state": "unknown", "metrics": {}}
            row["limitations"].append("source_changed_during_evaluation")
        if (row["kind"] == "natural" and row["quality"]["state"] == "observed"
                and row["host"] and row["configuration"]):
            configurations.add((row["host"], row["configuration"]))
    natural = sum(r["kind"] == "natural" and r["quality"]["state"] == "observed" for r in rows)
    usage = {}
    for row in rows:
        run, report = row["run_id"], row["usage"]
        if run not in usage or usage[run]["state"] == "unknown":
            usage[run] = report
    conflicts = {row["run_id"] for row in rows if "usage_unavailable_stale_or_conflicting" in row["limitations"]
                 or "source_changed_during_evaluation" in row["limitations"]}
    for run in conflicts:
        usage[run] = {"schema": USAGE_REPORT_SCHEMA, "run_id": run, "state": "unknown", "metrics": {}}
    return {"schema": "sulde-outcome-batch-v1", "samples": rows, "sample_count": len(rows),
            "evaluable_natural_samples": natural, "known_configurations": len(configurations),
            "batch_status": "sufficient_for_descriptive_review" if natural >= 3 and len(configurations) >= 2 else "insufficient_samples",
            "usage": aggregate_usage(list(usage.values())), "quality_scope": "declared_requirements_only",
            "semantic_verification": "not_inferred", "independent_quality_review": "not_inferred",
            "causal_benefit": "not_established", "model_calls_started": 0, "persisted": False, "business_authority": False}


def fit_view(envelope: dict, payload: dict, *, max_bytes: int = 65536) -> dict:
    """Bound additive detail against the actual envelope, without losing status.

    Only the closeout query uses this publisher. Original fields/goal feedback
    are never shortened; if those already exceed the limit, keep that failure.
    """
    import json
    from collections import Counter

    result = {**envelope, "payload": payload}

    def encoded():
        try:
            return json.loads(canonical_bytes(result, max_bytes=max_bytes))
        except ValueError as error:
            if str(error) != "JSON byte limit":
                raise
            return None

    full = encoded()
    if full is not None:
        return full
    original = {k: v for k, v in payload.items() if k != "completion_boundary"}
    canonical_bytes({**envelope, "payload": original}, max_bytes=max_bytes)
    boundary = payload["completion_boundary"]
    clauses = boundary["requirements"]
    summary = {**boundary, "omitted": ["declared_claim", "declared_scope", "observed_cases"],
               "detail_source_sha256": payload["source_sha256"],
               "requirements": [{**{k: r[k] for k in ("id", "version", "required", "assessment")},
                   "observed_outcomes": dict(Counter(c["outcome"] for c in r["observed_cases"]))}
                   for r in clauses]}
    result["payload"] = {**payload, "completion_boundary": summary}
    compact = encoded()
    if compact is not None:
        return compact
    # Extreme goal/receipt payloads may leave no space for per-clause details.
    # Keep conflict counts visible, with the unchanged source digest/remaining
    # lists above, rather than representing omitted rows as a complete empty set.
    summary = {**summary, "requirements": [], "omitted_requirements": len(clauses),
               "assessment_counts": dict(Counter(r["assessment"] for r in clauses)),
               "observed_outcomes": dict(Counter(c["outcome"] for r in clauses for c in r["observed_cases"])),
               "omitted": ["requirements"]}
    result["payload"] = {**payload, "completion_boundary": summary}
    compact = encoded()
    if compact is not None:
        return compact
    # Runtime source locations are redundant with producer.code_sha256 (the
    # digest of that entire list). Never discard business evidence/goal fields.
    result["sources"] = []
    result["diagnostics"] = [*envelope["diagnostics"],
        f"{len(envelope['sources'])} runtime source references omitted for output budget; "
        "producer.code_sha256 retains their identity"]
    return json.loads(canonical_bytes(result, max_bytes=max_bytes))


def _clause_sha256(clause: dict) -> str:
    return digest({**{k: clause.get(k) for k in ("id", "version", "required", "scope", "source")},
                   **{k: clause[k] for k in ("result_checks", "issue_refs", "accept_case_outcome_only") if k in clause},
                   "claim": clause.get("claim", clause.get("description"))})


def prepare_handoff(view: dict, successor: dict, *, budget_refs: list[str], unknown_effects: list[str],
                    definition_receipt_sha256: str | None = None) -> dict:
    result = assess(view)
    if definition_receipt_sha256 is not None:
        _sha(definition_receipt_sha256)
    if set(successor) != {"task_id", "slug", "output", "request_id"}:
        raise ValueError("invalid successor fields")
    for key in ("task_id", "slug", "request_id"):
        _token(successor[key])
    relative_path(successor["output"])
    if successor["task_id"] == view["binding"]["task_id"] or successor["slug"] == view["binding"]["task_id"]:
        raise ValueError("successor must have an independent task identity")
    if len(budget_refs) > 100 or len(unknown_effects) > 100:
        raise ValueError("handoff reference limit")
    for ref in budget_refs:
        _sha(ref)
    for ref in unknown_effects:
        _token(ref)
    sources = {}
    for clause in view["requirements"]:
        inputs = [clause["source"]] if "source" in clause else []
        inputs += [s for observation in clause.get("observations", []) for s in observation.get("inputs", [])]
        for source in inputs:
            previous = sources.get(source["path"])
            if previous and previous != source:
                raise ValueError("handoff source snapshots conflict")
            sources[source["path"]] = source
    return {"schema": "sulde-engineering-handoff-v1", "source_binding": view["binding"],
            **({"goal_alignment": view["goal_alignment"]} if "goal_alignment" in view else {}),
            "source_sha256": result["source_sha256"], "remaining": result["remaining"],
            "remaining_versions": {r["id"]: r.get("version") for r in view["requirements"] if r["id"] in result["remaining"]},
            "remaining_clause_sha256": {r["id"]: _clause_sha256(r) for r in view["requirements"] if r["id"] in result["remaining"]},
            "definition_receipt_sha256": definition_receipt_sha256,
            "source_snapshot": list(sources.values()),
            "successor": successor, "cumulative_budget_refs": budget_refs,
            "budget_coverage": "referenced-not-reset" if budget_refs else "unknown",
            "unknown_effects": [{"id": ref, "action": "inspect-before-retry"} for ref in unknown_effects],
            "authority_transferred": False, "execution_started": False}


def reconcile_handoff(root, binding: dict, request_id: str, budget, *, boundary="scope") -> dict:
    """Read current source-task facts, not an inherited successor completion claim."""
    re_mod = _load_sibling("requirement_evidence")
    FrozenReadSet, identity, project, receipts = re_mod.FrozenReadSet, re_mod.identity, re_mod.project, re_mod.receipts
    _token(request_id)
    with FrozenReadSet(budget) as snapshot:
        history = receipts(root, binding, budget)
        matches = [r for r in history if r["request_id"] == request_id]
        if len(matches) != 1 or matches[0]["operation"] != "prepare-handoff":
            raise ValueError("recorded handoff unavailable")
        receipt, handoff = matches[0], matches[0]["payload"]
        if (handoff.get("schema") != "sulde-engineering-handoff-v1"
                or identity(handoff["source_binding"]) != identity(binding)
                or handoff.get("authority_transferred") is not False
                or handoff.get("execution_started") is not False):
            raise ValueError("handoff source identity or authority mismatch")
        definitions = [r for r in history if r["operation"] == "requirements"]
        if not definitions:
            raise ValueError("source task requirements unavailable")
        latest = definitions[-1]
        if identity(latest["payload"]["binding"]) != identity(binding):
            raise ValueError("source task definition mismatch")
        view = project(root, latest["payload"], budget)
        origin = next((r for r in definitions if r["sha256"] == handoff.get("definition_receipt_sha256")
                       and r["revision"] < receipt["revision"]), None)
        original_clauses = {r["id"]: r for r in origin["payload"]["requirements"]} if origin else {}
        current = {r["id"]: r for r in view["requirements"]}
        resolved, remaining, unmatched = [], [], []
        for clause_id in handoff["remaining"]:
            clause = current.get(clause_id)
            version = handoff["remaining_versions"].get(clause_id)
            original = original_clauses.get(clause_id)
            fingerprint = handoff.get("remaining_clause_sha256", {}).get(clause_id)
            reason = ("handoff_definition_unrecorded" if not original or fingerprint != _clause_sha256(original)
                      else "requirement_changed_or_removed" if not clause or version != clause["version"]
                           or fingerprint != _clause_sha256(clause) else None)
            if reason:
                unmatched.append({"id": clause_id, "previous_version": version,
                                  "current_version": clause["version"] if clause else None,
                                  "reason": reason})
            elif clause["assessment"] == "supported" and latest["revision"] > receipt["revision"]:
                resolved.append(clause_id)
            else:
                remaining.append(clause_id)
        result = assess(view, boundary=boundary)
        if snapshot.finish()["changed_domains"]:
            raise ValueError("source facts changed during handoff reconciliation")
    unresolved_handoff = bool(remaining or unmatched)
    return {**result,
        "current_definition_status": result["status"],
        "status": "unverified" if unresolved_handoff and result["status"] in {
            "complete", "candidate-awaiting-independent-review"} else result["status"],
        "handoff_reconciliation": {
        "schema": "sulde-handoff-reconciliation-v1", "source_binding": binding,
        "handoff_sha256": receipt["sha256"], "requirements_receipt_sha256": latest["sha256"],
        "requirements_revision": latest["revision"], "successor": handoff["successor"],
        "previous_remaining": handoff["remaining"], "resolved_since_handoff": resolved,
        "status": "needs-review" if unresolved_handoff else "reconciled",
        "later_requirements_recorded": latest["revision"] > receipt["revision"],
        "still_remaining": remaining, "unmatched": unmatched,
        "new_remaining": [r for r in result["remaining"] if r not in handoff["remaining"]],
        "unknown_effects": handoff["unknown_effects"],
        "scope": "current-source-task-not-successor-acceptance", "authority_transferred": False,
        "persisted": False, "accepted": False}}


def consume_handoff(receipt: dict, *, task_id: str, slug: str, output: str, root=None, budget=None) -> dict:
    sealed = {k: v for k, v in receipt.items() if k != "sha256"}
    if receipt.get("sha256") != digest(sealed) or receipt.get("operation") != "prepare-handoff":
        raise ValueError("handoff receipt invalid")
    payload = receipt["payload"]
    if (payload.get("schema") != "sulde-engineering-handoff-v1"
            or payload.get("authority_transferred") is not False or payload.get("execution_started") is not False):
        raise ValueError("handoff cannot carry authority")
    target = payload["successor"]
    if (target["task_id"], target["slug"], target["output"]) != (task_id, slug, output):
        raise ValueError("handoff successor mismatch")
    if payload.get("source_snapshot"):
        if root is None:
            raise ValueError("handoff snapshot needs explicit root")
        import hashlib
        import time
        EvaluationBudget = _load_sibling("engineering_contract").EvaluationBudget
        read_bytes = _load_sibling("requirement_evidence").read_bytes
        if budget is None:
            budget = EvaluationBudget(time.monotonic() + 0.05)
        for source in payload["source_snapshot"]:
            if hashlib.sha256(read_bytes(root, source["path"], budget)).hexdigest() != source["sha256"]:
                raise ValueError("handoff source changed")
    if budget is not None and not budget.publishable():
        raise ValueError("handoff budget exhausted")
    result = {"handoff_sha256": receipt["sha256"], "remaining": payload["remaining"],
            "cumulative_budget_refs": payload["cumulative_budget_refs"],
            "unknown_effects": payload["unknown_effects"], "authority_transferred": False}
    if "assistance_budget" in payload:
        result["assistance_budget"] = payload["assistance_budget"]
    if "goal_alignment" in payload:
        result["goal_alignment"] = {**payload["goal_alignment"], "scope": "historical-source-task-not-successor-acceptance"}
    return result
