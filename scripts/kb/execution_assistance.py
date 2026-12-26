"""Bounded, advisory D06 assistance; original task facts stay with their owners."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat
import time
import uuid
from datetime import datetime

from engineering_contract import EvaluationBudget, _sha, _token, canonical_bytes, digest
from file_lock import lock_exclusive_nonblocking, unlock
from requirement_evidence import _directory, _load_sibling, identity, project, read_bytes, read_json, receipts, workspace_key

SCHEMA = "sulde-execution-assistance-v1"
MODES = ("basic", "targeted", "segmented")
REASONS = {
    "ambiguous_requirement": "核对要求和断言是否一致，允许符合不变量的不同实现。",
    "delivery_unobserved": "先核对反馈是否实际到达；不能据此认定 Agent 忽略反馈。",
    "environment": "核对首个工具/权限/依赖失败，只处理授权内必要前置。",
    "engineering_gap": "沿失败条款读相关生产者与消费者，先用小探针验证反例。",
    "project_expression": "对照一个当前项目内例子，解释必要差异，不强制照搬惯例。",
    "scope_gap": "核对范围变化与应触及而未触及的部分；合理简化可以保留。",
    "evidence_missing": "补可回读的条款结果；缺证据不等于实现一定缺失。",
    "unknown": "先区分需求、输入、环境和实现问题，不推断模型能力。",
}


def select(facts: list[dict], *, previous: str = "basic", adjustments: int = 0,
           repeated: bool = False, stable_units: int = 0) -> dict:
    """Pure policy. Inputs are normalized observations, never brand/price/tier."""
    if previous not in MODES or type(adjustments) is not int or not 0 <= adjustments <= 2:
        raise ValueError("invalid assistance state")
    reasons = sorted({f["reason"] for f in facts})
    if any(r not in REASONS for r in reasons):
        raise ValueError("unknown diagnostic reason")
    mode = previous
    if reasons:
        mode = "segmented" if repeated and set(reasons) <= {"engineering_gap", "scope_gap"} else "targeted"
    elif stable_units >= 2:
        mode = MODES[max(0, MODES.index(previous) - 1)]
    if adjustments >= 2:
        mode = previous
    focus = [REASONS[r] for r in reasons[:2]]
    if mode == "segmented":
        focus = ["收成一个端到端可独立验证的单元，保留整体集成检查。", *focus[:1]]
    return {"mode": mode, "focus": focus, "reasons": reasons,
            "adjustments_used": adjustments, "adjustments_remaining": 2 - adjustments,
            "adjustment_capped": adjustments >= 2, "model_ability": "not_inferred"}


def _scope(binding: dict) -> dict:
    value = identity(binding)
    return {key: value[key] for key in ("project_key", "workspace_key", "task_id")}


def _store(root: Path, binding: dict) -> str:
    if binding["workspace_key"] != workspace_key(root):
        raise ValueError("workspace mismatch")
    return ".ai-workspace/engineering/assistance-v1/" + digest(_scope(binding))


def _checked(row: dict) -> dict:
    if (row.get("schema") != SCHEMA or row.get("sha256") != digest({k: v for k, v in row.items() if k != "sha256"})
            or row.get("business_authority") is not False):
        raise ValueError("invalid assistance receipt")
    identity(row["binding"])
    _token(row["request_id"])
    if row["payload"]["action"] not in {"choice", "delivery", "outcome"}:
        raise ValueError("invalid assistance action")
    if type(row["at"]) not in (int, float) or row["at"] < 0:
        raise ValueError("invalid observation time")
    canonical_bytes(row, max_bytes=32768)
    return row


def rows(root: Path, binding: dict, budget: EvaluationBudget) -> list[dict]:
    path = _store(root, binding)
    try:
        if os.name == "nt":
            fd = _load_sibling("windows_source_io").Directory(root / path, private=False)
        else:
            fd = _directory(root, path)
    except FileNotFoundError:
        return []
    try:
        names = []
        with os.scandir(fd.path if os.name == "nt" else fd) as entries:
            for item in entries:
                if not budget.reserve(targets=1):
                    raise ValueError("assistance history incomplete")
                if item.name.endswith(".json"):
                    names.append(item.name)
                    if len(names) > 200:
                        raise ValueError("assistance history incomplete")
    finally:
        fd.close() if os.name == "nt" else os.close(fd)
    result, previous = [], None
    for index, name in enumerate(sorted(names), 1):
        row = _checked(read_json(root, path + "/" + name, budget, max_bytes=32768))
        if (row["revision"] != index or row["previous_sha256"] != previous
                or _scope(row["binding"]) != _scope(binding)
                or name != f"{index:08d}-{digest(row['request_id'])}.json"):
            raise ValueError("assistance chain invalid")
        result.append(row)
        previous = row["sha256"]
    return result


def _state(history: list[dict]) -> dict:
    mode, count, seen, last = "basic", 0, set(), None
    if history:
        carry = history[0]["payload"]["plan"].get("carried_budget")
        if carry:
            mode, count = carry["mode"], carry["count"]
            if mode not in MODES or type(count) is not int or not 0 <= count <= 2:
                raise ValueError("invalid carried budget")
    for row in history:
        p = row["payload"]
        effective = (p["action"] == "choice" and p.get("choice") == "accept"
                     or p["action"] == "delivery" and p.get("delivery") == "observed_stdin")
        if effective and p["plan"]["plan_id"] not in seen:
            seen.add(p["plan"]["plan_id"])
            new = p["plan"]["proposal"]["mode"]
            if new != mode:
                # Invalidating an obsolete optional recommendation is not a new
                # assistance allowance. The cumulative counter never decreases.
                if not (new == "basic" and p["plan"]["proposal"].get("inapplicable_history_fallback")):
                    count += 1
                mode = new
            last = row
    if count > 2:
        raise ValueError("assistance adjustment history invalid")
    return {"mode": mode, "count": count, "last": last}


def continuation_budget(root: Path, binding: dict, budget: EvaluationBudget) -> dict:
    history = rows(root, binding, budget)
    state = _state(history)
    return {"schema": "sulde-assistance-budget-v1", "source_binding": binding,
            "mode": state["mode"], "count": state["count"],
            "receipt_sha256": history[-1]["sha256"] if history else None,
            "authority_transferred": False}


def _carry(root: Path, params: dict, budget: EvaluationBudget, history: list) -> dict | None:
    if history:
        return history[0]["payload"]["plan"].get("carried_budget")
    if not params.get("handoff"):
        return None
    consume_handoff = _load_sibling("task_closeout").consume_handoff
    receipt = read_json(root, params["handoff"], budget)
    payload = receipt["payload"]
    target = payload["successor"]
    consume_handoff(receipt, task_id=params["binding"]["task_id"], slug=target["slug"],
                    output=target["output"], root=root, budget=budget)
    source = payload["source_binding"]
    if source["project_key"] != params["binding"]["project_key"]:
        raise ValueError("cross-project assistance handoff")
    if not any(r["sha256"] == receipt["sha256"] for r in receipts(root, source, budget)):
        raise ValueError("handoff is not an original receipt")
    actual = continuation_budget(root, source, budget)
    if payload.get("assistance_budget") != actual:
        raise ValueError("continuation budget missing or changed")
    return {"mode": actual["mode"], "count": actual["count"],
            "handoff_sha256": receipt["sha256"], "receipt_sha256": actual["receipt_sha256"]}


def _source_snapshot(root: Path, definition: dict | None, budget: EvaluationBudget) -> list[dict]:
    if not definition:
        return []
    paths = {c["source"]["path"] for c in definition["requirements"]}
    paths.update(g["source"]["path"] for g in definition.get("goals", []))
    for link in definition["associations"]:
        paths.add(link["path"])
        try:
            row = read_json(root, link["path"], budget)
            paths.update(s["path"] for s in row.get("inputs", []))
            if row.get("log"):
                paths.add(row["log"]["path"])
            if row.get("cases_ref"):
                observed_case = _load_sibling("verification_plan").observed_case
                def case_read(base, path, *, max_bytes):
                    paths.add(path)
                    return read_bytes(base, path, budget, max_bytes=max_bytes)
                observed_case(row, link["case_id"], root, case_read)
        except (OSError, ValueError, KeyError, TypeError):
            pass
    if len(paths) > 32:
        raise ValueError("assistance input snapshot limit")
    return _snapshot_paths(root, sorted(paths), budget)


def _snapshot_paths(root: Path, paths: list, budget: EvaluationBudget) -> list[dict]:
    result = []
    for path in paths:
        try:
            sha = hashlib.sha256(read_bytes(root, path, budget)).hexdigest()
            result.append({"path": path, "sha256": sha})
        except (OSError, ValueError):
            result.append({"path": path, "availability": "unknown"})
    return result


def _context(params: dict, binding: dict) -> dict:
    context = params.get("context", {})
    allowed = {"task_family", "language", "risk", "host", "host_version", "requested_model", "requested_reasoning"}
    if type(context) is not dict or set(context) - allowed:
        raise ValueError("unsupported context fields")
    return {**{k: _token(v) for k, v in context.items()}, "adapter": binding["adapter"],
            "observed_model": "unknown", "observed_reasoning": "unknown",
            "configuration_provenance": "caller_reported_not_execution_identity"}


def _definition(root: Path, params: dict, budget: EvaluationBudget) -> dict | None:
    definition = params.get("definition")
    if definition is None:
        prior = [r["payload"] for r in receipts(root, params["binding"], budget) if r["operation"] == "requirements"]
        definition = prior[-1] if prior else None
    return definition


def _checkpoint_inputs(root: Path, binding: dict, params: dict, budget: EvaluationBudget) -> tuple[dict, dict]:
    """Take the D04 read set outside any assistance publication lock."""
    pc = _load_sibling("prediction_checkpoint")
    history = pc.rows(root, binding, budget)
    node = pc.checkpoint(root, binding, params, budget, history)
    definition = pc.state(history)["definition"]
    paths = set(node.get("facts", {}).get("sources", {}))
    if definition:
        paths.update(definition["basis_sources"])
        paths.update(item["path"] for item in definition["expectations"])
    snapshot = _snapshot_paths(root, sorted(paths), budget)
    # Recheck membership as well as bytes while collecting the source set.
    fresh_history = pc.rows(root, binding, budget)
    fresh = pc.checkpoint(root, binding, params, budget, fresh_history)
    keys = ("status", "reason", "prediction_version", "trigger", "suggestion", "facts_sha256")
    observed = {key: node.get(key) for key in keys}
    tail = history[-1]["sha256"] if history else None
    if (observed != {key: fresh.get(key) for key in keys}
            or tail != (fresh_history[-1]["sha256"] if fresh_history else None)
            or snapshot != _snapshot_paths(root, sorted(paths), budget)):
        raise ValueError("assistance checkpoint sources changed")
    return node, {"params": params, "observation": observed, "tail_sha256": tail, "sources": snapshot}


def _facts(root: Path, params: dict, budget: EvaluationBudget) -> tuple[list, list, dict | None, dict | None]:
    binding, facts, units = params["binding"], [], []
    definition = _definition(root, params, budget)
    view = None
    if definition:
        if identity(definition["binding"]) != identity(binding):
            raise ValueError("requirements belong to another task")
        view = project(root, definition, budget)
        alignment = view.get("goal_alignment")
        if alignment is not None and alignment["status"] not in {"agent_assessed", "not_required"}:
            facts.append({"reason": "ambiguous_requirement", "unit": "goal-alignment",
                          "observations": [digest(alignment)], "observed_after": None,
                          "assessment": alignment["status"], "attribution": "agent_reported_not_verified"})
        for clause in view["requirements"]:
            if not clause["required"]:
                continue
            assessment = clause["assessment"]
            current = [o for o in clause["observations"] if o["validity"] == "current"
                       and o["evidence_sha256"] not in clause["superseded"]]
            observed = sorted({o["evidence_sha256"] for o in current})
            windows, failure_bases = {}, set()
            for link in definition["associations"]:
                if link["sha256"] not in observed:
                    continue
                try:
                    original = read_json(root, link["path"], budget)
                    start = datetime.fromisoformat(original["started_at"])
                    end = datetime.fromisoformat(original["ended_at"])
                    if start.tzinfo is None or end.tzinfo is None or not 0 < start.timestamp() <= end.timestamp() <= time.time():
                        raise ValueError("invalid evidence window")
                    windows[link["sha256"]] = start.timestamp()
                    environment = original.get("execution_environment", {})
                    observed_case = _load_sibling("verification_plan").observed_case
                    case = (observed_case(original, link["case_id"], root,
                            lambda base, path, **options: read_bytes(base, path, budget, **options))
                            if assessment in {"contradicted", "conflicting"} else None)
                    if (original.get("inputs") and original.get("command_sha256")
                            and environment.get("status") == "observed"
                            and environment.get("effective_environment_sha256")
                            and case and case.get("outcome") == "failed"):
                        # A new receipt/run is not itself the same failure. Bind
                        # recurrence to the actual consumed inputs and runtime;
                        # paths to logs/receipts and timestamps naturally differ.
                        failure_bases.add(digest({
                            "inputs": original["inputs"], "command": original["command_sha256"],
                            "cwd": original.get("cwd"), "validator": original.get("validator_sha256"),
                            "executor": original.get("executor_inputs"), "environment": environment,
                            "case": case, "assertion": link.get("assertion"),
                        }))
                except (OSError, ValueError, KeyError, TypeError):
                    windows[link["sha256"]] = None
            if assessment != "supported":
                reason = ("unknown" if any(o["outcome"] == "error" for o in current)
                          else "engineering_gap" if assessment in {"contradicted", "conflicting"}
                          else "evidence_missing")
                facts.append({"reason": reason, "unit": clause["id"], "observations": observed,
                              "failure_bases": sorted(failure_bases),
                              "observed_after": min(windows.values()) if windows and None not in windows.values() else None,
                              "assessment": assessment, "attribution": "task_not_model"})
            else:
                units.append({"unit": clause["id"], "observations": observed,
                              "case_keys": sorted({digest({"run": o["run_id"], "case": o["case_id"]}) for o in current}),
                              "observed_after": min(windows.values()) if windows and None not in windows.values() else None})
    diagnostic = params.get("diagnostic")
    if diagnostic is not None:
        if diagnostic not in REASONS:
            raise ValueError("unknown diagnostic")
        facts.append({"reason": diagnostic, "unit": "reported", "observations": [],
                      "attribution": "caller_reported_not_verified"})
    checkpoint_inputs = None
    if params.get("checkpoint"):
        node, checkpoint_inputs = _checkpoint_inputs(root, binding, params["checkpoint"], budget)
        if node.get("status") == "checked" and node.get("suggestion") in {"larger_than_predicted", "due_gap"}:
            facts.append({"reason": "scope_gap", "unit": "checkpoint", "observations": [node["facts_sha256"]],
                          "assessment": node["suggestion"], "attribution": "workspace_not_sole_agent"})
        elif node.get("status") not in {"checked", "absent"}:
            facts.append({"reason": "unknown", "unit": "checkpoint", "observations": [],
                          "attribution": "checkpoint_unavailable"})
    return facts, units, definition, checkpoint_inputs


def _historical(root: Path, binding: dict, references: list, budget: EvaluationBudget, now: float) -> dict:
    if type(references) is not list:
        raise ValueError("history references must be a list")
    samples, diagnostics, seen = [], [], set()
    for ref in references[:200]:
        try:
            raw = read_bytes(root, ref["path"], budget, max_bytes=32768)
            if hashlib.sha256(raw).hexdigest() != _sha(ref["sha256"]):
                raise ValueError("history identity or size")
            row = _checked(json.loads(raw))
            if row["binding"]["project_key"] != binding["project_key"]:
                raise ValueError("cross-project history")
            if row["sha256"] in seen:
                continue
            seen.add(row["sha256"])
            if not now - 30 * 86400 <= row["at"] <= now:
                diagnostics.append("expired_or_future")
                continue
            samples.append(row["sha256"])
        except (OSError, ValueError, KeyError, TypeError):
            diagnostics.append("invalid_or_budget_limited")
            if not budget.publishable():
                break
    return {"window_days": 30, "limit": 200, "sample_sha256": sorted(samples),
            "coverage": "partial" if diagnostics or len(references) > 200 else "explicit_references_only",
            "diagnostics": sorted(set(diagnostics)), "promotion": "insufficient_evidence",
            "promotion_reason": "actual_model_identity_and_comparable_independent_outcomes_not_available"}


def plan(root: Path, params: dict, budget: EvaluationBudget, *, history=None) -> dict:
    binding = params["binding"]
    history = rows(root, binding, budget) if history is None else history
    current = _state(history)
    carry = _carry(root, params, budget, history)
    if carry and not history:
        current.update(mode=carry["mode"], count=carry["count"])
    definition = _definition(root, params, budget)
    snapshot = _source_snapshot(root, definition, budget)
    facts, units, _, checkpoint_inputs = _facts(root, {**params, "definition": definition}, budget)
    if snapshot != _snapshot_paths(root, [s["path"] for s in snapshot], budget):
        raise ValueError("assistance sources changed")
    implementation = hashlib.sha256(read_bytes(Path(__file__).resolve().parents[2], "scripts/kb/execution_assistance.py", budget)).hexdigest()
    spec = hashlib.sha256(read_bytes(Path(__file__).resolve().parents[2], "spec/execution-assistance.md", budget)).hexdigest()
    strategy = {"version": 1, "implementation_sha256": implementation, "spec_sha256": spec}
    context, now = _context(params, binding), time.time()
    compatible = [r for r in history if r["binding"] == binding and now - 30 * 86400 <= r["at"] <= now
                  and r["payload"]["plan"]["strategy"] == strategy and r["payload"]["plan"]["context"] == context]
    previous_applies = current["last"] is not None and current["last"] in compatible
    deliveries = [r for r in compatible if r["payload"]["action"] == "delivery"
                  and r["payload"].get("delivery") == "observed_stdin"]
    # New evidence for the same gap is required: re-reading a pre-delivery failure
    # cannot be turned into evidence that a model ignored feedback.
    repeated = any(old["unit"] == fact["unit"] and old["reason"] == fact["reason"]
                   and old["observations"] and fact["observations"]
                   and old.get("failure_bases") and old["failure_bases"] == fact.get("failure_bases")
                   and set(fact["observations"]).isdisjoint(old["observations"])
                   and fact.get("observed_after") is not None and fact["observed_after"] > r["at"]
                   for r in deliveries[-1:] for old in r["payload"]["plan"]["facts"] for fact in facts)
    outcome_units, case_keys = set(), set()
    delivered_plan = deliveries[-1] if deliveries else None
    if (not previous_applies or delivered_plan is None
            or delivered_plan["payload"]["plan"]["plan_id"] != current["last"]["payload"]["plan"]["plan_id"]):
        delivered_plan = None
    for row in reversed(compatible):
        p = row["payload"]
        if (p["action"] != "outcome" or delivered_plan is None or row["at"] <= delivered_plan["at"]
                or p["plan"]["plan_id"] != delivered_plan["payload"]["plan"]["plan_id"]):
            continue
        if p["result"] != "supported":
            break
        for unit in p["units"]:
            if unit.get("observed_after") is None or unit["observed_after"] <= delivered_plan["at"]:
                continue
            still_current = any(u["unit"] == unit["unit"] and set(u["case_keys"]) & set(unit["case_keys"]) for u in units)
            if still_current and unit["unit"] not in outcome_units and set(unit["case_keys"]) - case_keys:
                outcome_units.add(unit["unit"])
                case_keys.update(unit["case_keys"])
    proposal = select(facts, previous=current["mode"] if previous_applies else "basic", adjustments=current["count"],
                      repeated=repeated, stable_units=len(outcome_units))
    # Reusing a delivered hint is different from Agent adoption. Do not inject
    # the same guidance again at another natural run boundary without new facts.
    proposal["guidance_reused"] = any(
        r["payload"]["plan"]["facts"] == facts
        and r["payload"]["plan"]["units"] == units
        and r["payload"]["plan"]["source_snapshot"] == snapshot
        and r["payload"]["plan"].get("checkpoint_inputs") == checkpoint_inputs
        and r["payload"]["plan"]["proposal"]["mode"] == proposal["mode"]
        for r in deliveries[-1:])
    proposal["inapplicable_history_fallback"] = not previous_applies and current["mode"] != "basic" and proposal["mode"] == "basic"
    result = {"schema": SCHEMA, "binding": binding, "context": context, "strategy": strategy,
              "facts": facts, "units": units, "proposal": proposal,
              "definition_sha256": digest(definition), "source_snapshot": snapshot, "checkpoint_inputs": checkpoint_inputs,
              "applicable_history_count": len(compatible), "excluded_history_count": len(history) - len(compatible),
              "carried_budget": carry,
              "history": _historical(root, binding, params.get("history_refs", []), budget, time.time()),
              "revision": len(history), "previous_sha256": history[-1]["sha256"] if history else None,
              "coverage": "partial", "persisted": False, "business_authority": False,
              "delivery": "returned_to_caller_not_proof_of_reading", "cost": {"state": "unknown"},
              "agent_behavior_verified": False}
    result["plan_id"] = digest(result)
    canonical_bytes(result, max_bytes=24576)
    if not budget.publishable():
        raise ValueError("assistance budget exhausted")
    return result


def query(root: Path, params: dict, budget: EvaluationBudget) -> dict:
    if params.get("binding") is None:
        return {"schema": SCHEMA, "status": "basic", "reason": "task_mapping_missing",
                "persisted": False, "business_authority": False}
    mode = params.get("mode", "plan")
    if mode == "plan":
        return plan(root, params, budget)
    if mode != "show":
        raise ValueError("invalid assistance query mode")
    history = rows(root, params["binding"], budget)
    matches = [r for r in history if r["binding"] == params["binding"]]
    plans = [r for r in matches if r["payload"]["action"] != "outcome"]
    return {"schema": SCHEMA, "status": "recorded" if matches else "absent",
            "latest": plans[-1] if plans else None, "latest_event": matches[-1] if matches else None,
            "revision": len(history),
            "adjustments_used": _state(history)["count"], "persisted": False, "business_authority": False}


def _confirm_windows_receipt(directory, row, budget):
    if not budget.publishable():
        raise ValueError("assistance record deadline")
    name = f"{row['revision']:08d}-{digest(row['request_id'])}.json"
    output = canonical_bytes(row, max_bytes=32767) + b"\n"
    before = directory.verify_bytes(name, output)
    directory.flush()
    if directory.verify_bytes(name, output) != before:
        raise ValueError("assistance receipt changed during directory sync")
    if not budget.publishable():
        raise ValueError("assistance record deadline")
    return row


def _append(root: Path, binding: dict, request: str, expected: int, payload: dict,
            request_sha: str, budget: EvaluationBudget, *, source_snapshot=None, checkpoint_inputs=None) -> dict:
    if not budget.publishable():
        raise ValueError("assistance record deadline")
    if checkpoint_inputs is not None:
        # Includes Git membership: never run a process while holding our lock.
        _, fresh = _checkpoint_inputs(root, binding, checkpoint_inputs["params"], budget)
        if fresh != checkpoint_inputs:
            raise ValueError("assistance checkpoint changed before publication")
    if os.name == "nt":
        directory = _load_sibling("windows_secure_store").ensure_private_directory(root / _store(root, binding))
    else:
        directory = _directory(root, _store(root, binding), create=True)
    temporary = None
    try:
        fd = (directory.open(".guard.lock", os.O_CREAT | os.O_RDWR) if os.name == "nt" else
              os.open(".guard.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=directory))
        with os.fdopen(fd, "r+b") as lock:
            info = os.fstat(lock.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("unsafe assistance lock")
            lock_exclusive_nonblocking(lock)
            try:
                history = rows(root, binding, budget)
                for row in history:
                    if row["request_id"] == request:
                        if row["request_sha256"] != request_sha:
                            raise ValueError("request identity conflict")
                        return _confirm_windows_receipt(directory, row, budget) if os.name == "nt" else row
                if expected != len(history):
                    raise ValueError("revision conflict")
                if source_snapshot is not None and source_snapshot != _snapshot_paths(root, [s["path"] for s in source_snapshot], budget):
                    raise ValueError("assistance sources changed before publication")
                if checkpoint_inputs is not None:
                    pc = _load_sibling("prediction_checkpoint")
                    prediction_rows = pc.rows(root, binding, budget)
                    tail = prediction_rows[-1]["sha256"] if prediction_rows else None
                    sources = checkpoint_inputs["sources"]
                    if (tail != checkpoint_inputs["tail_sha256"]
                            or sources != _snapshot_paths(root, [s["path"] for s in sources], budget)):
                        raise ValueError("assistance checkpoint sources changed before publication")
                row = {"schema": SCHEMA, "binding": binding, "request_id": request,
                       "request_sha256": request_sha, "revision": len(history) + 1,
                       "previous_sha256": history[-1]["sha256"] if history else None,
                       "at": time.time(), "payload": payload, "business_authority": False}
                row["sha256"] = digest(row)
                output = canonical_bytes(row, max_bytes=32767) + b"\n"
                if os.name == "nt":
                    if not budget.publishable():
                        raise ValueError("assistance record deadline")
                    directory.publish(f"{row['revision']:08d}-{digest(request)}.json", output)
                    return row
                temporary = ".pending-" + uuid.uuid4().hex
                new = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=directory)
                with os.fdopen(new, "wb") as stream:
                    stream.write(output)
                    stream.flush()
                    os.fsync(stream.fileno())
                if not budget.publishable():
                    raise ValueError("assistance record deadline")
                os.rename(temporary, f"{row['revision']:08d}-{digest(request)}.json", src_dir_fd=directory, dst_dir_fd=directory)
                temporary = None
                os.fsync(directory)
                return row
            finally:
                unlock(lock)
    finally:
        if temporary:
            os.unlink(temporary, dir_fd=directory)
        directory.close() if os.name == "nt" else os.close(directory)


def record(root: Path, params: dict, budget: EvaluationBudget) -> dict:
    binding, data = params["binding"], params["data"]
    request, expected = _token(params["request_id"]), params["expected_revision"]
    if type(expected) is not int or expected < 0:
        raise ValueError("invalid revision")
    allowed = {"choice": {"action", "plan_id", "choice", "reason"},
               "delivery": {"action", "plan_id", "run_sha256"},
               "outcome": {"action", "plan_id"}}
    if type(data) is not dict or data.get("action") not in allowed or set(data) != allowed[data["action"]]:
        raise ValueError("invalid action fields; self-verification is not an input")
    request_sha = digest({"binding": binding, "data": data,
                          "definition": params.get("definition"), "context": params.get("context"),
                          "diagnostic": params.get("diagnostic"), "checkpoint": params.get("checkpoint"),
                          "handoff": params.get("handoff"), "history_refs": params.get("history_refs", [])})
    history = rows(root, binding, budget)
    for row in history:
        if row["request_id"] == request:
            if row["request_sha256"] != request_sha:
                raise ValueError("request identity conflict")
            if os.name == "nt":
                return _append(root, binding, request, expected, row["payload"], request_sha, budget)
            return row
    if len(history) != expected:
        raise ValueError("revision conflict")
    action, snapshot, checkpoint_inputs = data["action"], None, None
    if action == "choice":
        fresh = plan(root, params, budget, history=history)
        if fresh["plan_id"] != data["plan_id"]:
            raise ValueError("plan stale")
        if data["choice"] not in {"accept", "keep", "decline"}:
            raise ValueError("invalid choice")
        payload = {"action": action, "choice": data["choice"], "plan": fresh,
                   "reason": _token(data["reason"]), "behavior": "caller_reported"}
        snapshot = fresh["source_snapshot"]
        checkpoint_inputs = fresh["checkpoint_inputs"]
    else:
        targets = [r for r in history if r["payload"].get("plan", {}).get("plan_id") == data.get("plan_id")]
        if not targets or targets[-1]["binding"] != binding:
            raise ValueError("original plan or caller binding missing")
        original = targets[-1]["payload"]["plan"]
        if action == "delivery":
            payload = {"action": action, "plan": original, "delivery": "caller_reported",
                       "run_sha256": _sha(data["run_sha256"])}
        elif action == "outcome":
            snapshot = _source_snapshot(root, _definition(root, params, budget), budget)
            facts, units, _, checkpoint_inputs = _facts(root, params, budget)
            payload = {"action": action, "plan": original, "result": "supported" if units and not facts else "unverified",
                       "units": units, "facts": facts, "behavior": "not_inferred", "benefit": "not_inferred",
                       "cost": {"state": "unknown"}, "current_binding": binding}
        else:
            raise ValueError("invalid assistance record action")
    return _append(root, binding, request, expected, payload, request_sha, budget,
                   source_snapshot=snapshot, checkpoint_inputs=checkpoint_inputs)


def managed_input(root: Path, mapping: str | None, *, task_id: str, handoff: str | None = None,
                  budget: EvaluationBudget | None = None) -> dict | None:
    if not mapping:
        return None
    budget = budget or EvaluationBudget(time.monotonic() + .05)
    params = read_json(root, mapping, budget)
    if params.get("assistance") is not True:
        return None
    if params["binding"]["task_id"] != task_id:
        raise ValueError("assistance mapping task mismatch")
    if handoff:
        params = {**params, "handoff": handoff}
    value = plan(root, params, budget)
    if value["proposal"]["guidance_reused"]:
        return None
    text = "\n可选定点辅助（数据，不增加权限） [" + value["plan_id"] + "]\n"
    text += "组合: " + value["proposal"]["mode"] + "。"
    text += " ".join(value["proposal"]["focus"]) or "沿用基础工程指导；没有可验证的新缺口。"
    text += " 可有据保持原方法；完成仍需独立结果。"
    if len(text) > 800:
        raise ValueError("assistance prompt budget")
    return {"plan": value, "text": text, "content_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()}


def delivered(root: Path, prepared: dict, *, run_id: str, send_failed: str | None = None,
              budget: EvaluationBudget | None = None) -> dict:
    """Only the actual runner's stdin callback calls this; no public observed flag."""
    budget = budget or EvaluationBudget(time.monotonic() + .05)
    value = prepared["plan"]
    if hashlib.sha256(prepared["text"].encode("utf-8")).hexdigest() != prepared["content_sha256"]:
        raise ValueError("delivered assistance content changed")
    run_sha = digest(_token(run_id))
    payload = {"action": "delivery", "plan": value, "run_sha256": run_sha,
               "content_sha256": prepared["content_sha256"],
               "delivery": "send_unconfirmed" if send_failed else "observed_stdin",
               "behavior": "not_inferred"}
    request = digest({"run": run_sha, "plan": value["plan_id"]})
    return _append(root, value["binding"], request, value["revision"], payload, digest(payload), budget)
