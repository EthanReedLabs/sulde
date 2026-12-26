"""Task-definition-bound v2 predictions. A pull observer, not a task gate."""
from __future__ import annotations

from contextlib import ExitStack, closing
import hashlib
import json
import os
from pathlib import Path
import re
import uuid

from engineering_contract import EvaluationBudget, _token, canonical_bytes, digest, relative_path
from execution_judgment import FROZEN_TRIGGERS
from incremental_facts import match_entry, split_by_expected
from requirement_evidence import _directory, _load_sibling, identity, read_bytes, workspace_key, active_read_set
from task_context import allowed, fingerprints, git_read, snapshot

try:
    from sulde.platform.correction_lock import exclusive_store_lock
except ImportError:
    import sulde_paths as _bootstrap  # noqa: F401
    from sulde.platform.correction_lock import exclusive_store_lock

SCHEMA = "sulde-prediction-checkpoint-v2"
OPERATIONS = {"prediction", "checkpoint", "judgment", "feedback-outcome"}
ROLES = {"required_change", "conditional_change", "basis_only"}


def _store(root: Path, binding: dict) -> str:
    if identity(binding)["workspace_key"] != workspace_key(root):
        raise ValueError("prediction root mismatch")
    return ".ai-workspace/engineering/prediction-v2/" + digest(identity(binding))


def _scan_json_names(fd, *, win: bool, budget: EvaluationBudget) -> list[str]:
    names = []
    with os.scandir(fd.path if win else fd) as entries:
        for entry in entries:
            if not budget.reserve(targets=1):
                raise ValueError("prediction history budget")
            if entry.name.endswith(".json"):
                names.append(entry.name)
    names.sort()
    return names


def rows(root: Path, binding: dict, budget: EvaluationBudget) -> list[dict]:
    backend = _load_sibling("platform_runtime").require_backend("prediction_checkpoint")
    location = _store(root, binding)
    win = backend == "windows"
    with ExitStack() as leases:
        try:
            if win:
                fd = leases.enter_context(
                    closing(_load_sibling("windows_source_io").open_directory(root, location, private=False))
                )
            else:
                fd = _directory(root, location)
                leases.callback(os.close, fd)
        except FileNotFoundError:
            return []
        observed = active_read_set(budget)
        if observed is not None:
            observed.watch_directory(root, location, fd)
        names = _scan_json_names(fd, win=win, budget=budget)
        if not win:
            leases.pop_all().close()
        result, previous = [], None
        for count, name in enumerate(names, 1):
            if win and observed is None:
                raw = _load_sibling("windows_source_io").read_from(fd, name, budget)[0]
                value = json.loads(raw)
            else:
                value = json.loads(read_bytes(root, location + "/" + name, budget))
            sealed = {k: v for k, v in value.items() if k != "sha256"}
            if (value.get("schema") != SCHEMA or value.get("sha256") != digest(sealed)
                    or value.get("revision") != count or value.get("previous_sha256") != previous
                    or value.get("operation") not in OPERATIONS or identity(value["binding"]) != identity(binding)
                    or name != f"{count:08d}-{digest(value['request_id'])}.json"):
                raise ValueError("invalid prediction receipt chain")
            result.append(value)
            previous = value["sha256"]
        return result


def state(history: list[dict]) -> dict:
    result = {"status": "absent", "version": 0, "definition": None, "checkpoints": [], "owner": None}
    for row in history:
        body = row["payload"]
        if row["operation"] == "prediction":
            action = body["action"]
            if action not in {"open", "revise", "close"}:
                raise ValueError("invalid prediction operation")
            if action == "open" and result["status"] != "absent" or action != "open" and result["status"] != "open":
                raise ValueError("invalid prediction transition")
            if action == "close":
                result["status"] = "closed"
            else:
                if body["version"] != result["version"] + 1:
                    raise ValueError("prediction version discontinuity")
                result.update(status="open", version=body["version"], definition=body["definition"],
                              owner=row["binding"]["caller_instance"])
        elif row["operation"] == "checkpoint":
            if result["status"] != "open" or body["prediction_version"] != result["version"]:
                raise ValueError("checkpoint outside prediction")
            result["checkpoints"].append(row)
    return result


def _definition(root: Path, value: dict, budget: EvaluationBudget) -> dict:
    if type(value) is not dict or set(value) != {"baseline", "timing", "expectations"}:
        raise ValueError("explicit baseline, timing and expectations required")
    baseline = value["baseline"]
    if not isinstance(baseline, str) or not re.fullmatch(r"[0-9a-f]{40,64}", baseline):
        raise ValueError("full frozen Git OID required, not a task epoch")
    actual = git_read(root, ["rev-parse", "--verify", baseline + "^{commit}"], budget).decode().strip()
    if actual != baseline or value["timing"] not in {"before_change", "post_hoc"}:
        raise ValueError("invalid baseline or prediction timing")
    expectations = value["expectations"]
    if type(expectations) is not list or not 1 <= len(expectations) <= 40:
        raise ValueError("bounded expectations required")
    seen = set()
    for item in expectations:
        if set(item) != {"path", "role", "due_node"} or item["role"] not in ROLES:
            raise ValueError("invalid expected path role")
        path = relative_path(item["path"])
        if path in seen or not allowed(path) or item["due_node"] not in FROZEN_TRIGGERS:
            raise ValueError("invalid or duplicate expected path")
        seen.add(path)
    current = _facts(root, baseline, budget)
    basis = [i["path"] for i in expectations if i["role"] == "basis_only"]
    return {**value, "initial_dirty": current["sources"],
            "basis_sources": fingerprints(snapshot(root, basis, budget)),
            "attribution": "initial dirty sources predate this prediction; author unknown"}


def _facts(root: Path, baseline: str, budget: EvaluationBudget) -> dict:
    changed = git_read(root, ["diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z", baseline, "--"], budget)
    untracked = git_read(root, ["ls-files", "--others", "--exclude-standard", "-z"], budget)
    names = sorted({p.decode("utf-8") for p in (changed + b"\0" + untracked).split(b"\0") if p})
    selected = [p for p in names if allowed(p)]
    if len(selected) > 60:
        raise ValueError("checkpoint diff budget")
    return {"changed_paths": selected, "sources": fingerprints(snapshot(root, selected, budget)),
            "excluded_count": len(names) - len(selected)}


def checkpoint(root: Path, binding: dict, params: dict, budget: EvaluationBudget,
               history: list[dict] | None = None) -> dict:
    history = rows(root, binding, budget) if history is None else history
    projected = state(history)
    if projected["status"] != "open":
        return {"status": projected["status"], "persisted": False, "coverage": "unknown"}
    if projected["owner"] != binding["caller_instance"]:
        return {"status": "unavailable", "reason": "caller_identity_changed", "persisted": False}
    if params.get("prediction_version") != projected["version"]:
        return {"status": "stale", "reason": "prediction_version_changed", "persisted": False}
    trigger = params["trigger"]
    if trigger not in FROZEN_TRIGGERS:
        raise ValueError("unknown checkpoint trigger")
    definition = projected["definition"]
    facts = _facts(root, definition["baseline"], budget)
    basis = fingerprints(snapshot(root, list(definition["basis_sources"]), budget))
    if any(row["availability"] not in {"available", "missing"} for row in [*facts["sources"].values(), *basis.values()]):
        return {"status": "unavailable", "reason": "source_unreadable", "coverage": "unknown",
                "suggestion": None, "persisted": False}
    drift = [p for p in basis if basis[p] != definition["basis_sources"][p]]
    expected = [i["path"] for i in definition["expectations"] if i["role"] != "basis_only"]
    split = split_by_expected(facts["changed_paths"], expected)
    initial = definition["initial_dirty"]
    # Preexisting, byte-identical changes are observed, not charged to this attempt.
    outside = [p for p in split["outside_expected"] if facts["sources"].get(p) != initial.get(p)]
    due = [i["path"] for i in definition["expectations"] if i["role"] == "required_change"
           and i["due_node"] == trigger and not any(match_entry(p, i["path"]) for p in facts["changed_paths"])]
    previous = next((r["payload"]["facts"] for r in reversed(projected["checkpoints"])
                     if r["payload"]["prediction_version"] == projected["version"]), None)
    delta = None if previous is None else [p for p in sorted(set(facts["sources"]) | set(previous["sources"]))
                                         if facts["sources"].get(p) != previous["sources"].get(p)]
    # Validate membership as well as known bytes. Observer receipts are excluded
    # from both samples; their count is diagnostic, not a business input.
    checked = _facts(root, definition["baseline"], budget)
    if (checked["changed_paths"] != facts["changed_paths"] or checked["sources"] != facts["sources"]
            or basis != fingerprints(snapshot(root, list(basis), budget))):
        return {"status": "stale", "reason": "source_changed_during_checkpoint",
                "suggestion": None, "persisted": False}
    verdict = None if drift else "larger_than_predicted" if outside else "due_gap" if due else "as_predicted"
    feedback = []
    for label, paths in (("Outside prediction", outside), ("Required at this node, untouched", due), ("Basis changed", drift)):
        if paths:
            feedback.append(label + ": " + ", ".join(paths)[:280])
    supplement_count = sum(bool(r["payload"].get("feedback")) for r in projected["checkpoints"])
    if supplement_count >= 6:
        feedback = []
    return {"schema": SCHEMA, "status": "stale" if drift else "checked", "coverage": "partial",
            "prediction_version": projected["version"], "trigger": trigger, "timing": definition["timing"],
            "route": "checkpoint_result", "facts": facts, "node_delta": delta,
            "comparison": "task_baseline_to_worktree", "attribution": "workspace observation, not sole-agent authorship",
            "basis_drift": drift, "outside_expected": outside, "due_gaps": due,
            "suggestion": verdict, "semantic_completion": "unverified", "feedback": feedback[:3],
            "supplement_limit_reached": supplement_count >= 6,
            # Observer receipts are excluded inputs. Their growing inventory
            # cannot turn an unchanged business source set into new evidence.
            "facts_sha256": digest({"sources": facts["sources"], "changed_paths": facts["changed_paths"],
                                     "basis": basis, "version": projected["version"]}),
            "delivery": "returned_to_caller_not_proof_of_reading", "persisted": False}


def _payload(root: Path, binding: dict, op: str, data: dict, history: list[dict], budget: EvaluationBudget) -> dict:
    projected = state(history)
    if op == "prediction":
        action = data["action"]
        if (action == "open" and projected["status"] != "absent"
                or action in {"revise", "close"} and projected["status"] != "open"
                or action not in {"open", "revise", "close"}):
            raise ValueError("closed predictions cannot revive; use a new task thread")
        if projected["owner"] and projected["owner"] != binding["caller_instance"]:
            raise ValueError("caller identity changed")
        return {"action": action, "version": projected["version"] + (action != "close"),
                "definition": _definition(root, data["definition"], budget) if action != "close" else None}
    if projected["status"] != "open" or projected["owner"] != binding["caller_instance"]:
        raise ValueError("no open prediction for this caller")
    if op == "checkpoint":
        return checkpoint(root, binding, data, budget, history)
    target = next((r for r in history if r["operation"] == "checkpoint" and r["sha256"] == data.get("checkpoint_sha256")), None)
    if target is None or target["payload"].get("prediction_version") != projected["version"]:
        raise ValueError("checkpoint missing or superseded")
    if op == "judgment":
        if data["disposition"] not in {"accept", "defer", "reject", "reasonable_simplification"}:
            raise ValueError("invalid disposition")
        if not isinstance(data.get("reason"), str) or not 0 < len(data["reason"].strip()) <= 1200:
            raise ValueError("bounded judgment reason required")
        return {"checkpoint_sha256": target["sha256"], "disposition": data["disposition"],
                "reason": data["reason"], "stage": "disposition", "evidence_status": "agent_statement"}
    references = data.get("references", [])
    if type(references) is not list or not 1 <= len(references) <= 3:
        raise ValueError("bounded outcome source references required")
    checked = []
    for ref in references:
        raw = read_bytes(root, relative_path(ref["path"]), budget)
        if hashlib.sha256(raw).hexdigest() != ref["sha256"]:
            raise ValueError("outcome source changed")
        checked.append({"path": ref["path"], "sha256": ref["sha256"]})
    # Receipt verifies referenced bytes only. It cannot appoint its caller an
    # independent verifier or promote self-reported behavior to success.
    return {"checkpoint_sha256": target["sha256"], "references": checked,
            "stage": "outcome_reference", "evidence_status": "referenced_not_independently_verified"}


def _confirm_windows_receipt(directory, row: dict, budget: EvaluationBudget) -> dict:
    if not budget.publishable():
        raise ValueError("late prediction publication")
    name = f"{row['revision']:08d}-{digest(row['request_id'])}.json"
    raw = canonical_bytes(row)
    before = directory.verify_bytes(name, raw)
    directory.flush()
    if directory.verify_bytes(name, raw) != before:
        raise ValueError("prediction receipt changed during directory sync")
    if not budget.publishable():
        raise ValueError("late prediction publication")
    return row


def _publish_posix(directory: int, filename: str, raw: bytes, budget: EvaluationBudget) -> None:
    temporary: str | None = ".pending-" + uuid.uuid4().hex
    try:
        new_fd = os.open(
            temporary,
            os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
            0o600,
            dir_fd=directory,
        )
        with os.fdopen(new_fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        if not budget.publishable():
            raise ValueError("late prediction publication")
        os.rename(temporary, filename, src_dir_fd=directory, dst_dir_fd=directory)
        temporary = None
        os.fsync(directory)
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary, dir_fd=directory)
            except FileNotFoundError:
                pass


def _replay_existing(
    root: Path,
    binding: dict,
    op: str,
    data: dict,
    request: str,
    request_sha: str,
    history: list[dict],
    budget: EvaluationBudget,
    *,
    backend: str,
    directory,
) -> dict | None:
    for row in history:
        if row["request_id"] != request:
            continue
        if row["request_sha256"] != request_sha:
            raise ValueError("request identity conflict")
        if op == "checkpoint":
            fresh = checkpoint(root, binding, data, budget, history)
            if fresh.get("facts_sha256") != row["payload"].get("facts_sha256"):
                raise ValueError("checkpoint request names old facts; use a new request identity")
        if backend == "windows":
            return _confirm_windows_receipt(directory, row, budget)
        return row
    return None


def record(root: Path, binding: dict, op: str, params: dict, budget: EvaluationBudget) -> dict:
    if op not in OPERATIONS:
        raise ValueError("unsupported prediction operation")
    request = _token(params["request_id"])
    expected = params["expected_revision"]
    if type(expected) is not int or expected < 0:
        raise ValueError("invalid CAS revision")
    data = params["data"]
    request_sha = digest({"operation": op, "binding": binding, "data": data})
    # Ordinary tasks never create prediction state merely by asking for a node.
    original = rows(root, binding, budget)
    if not original and op != "prediction":
        return {"status": "absent", "persisted": False}
    backend = _load_sibling("platform_runtime").require_backend("prediction_checkpoint")
    location = _store(root, binding)
    with exclusive_store_lock(
        root, location, ".guard.lock", operation="correction_lock", private=True
    ) as (directory, _handle):
        history = rows(root, binding, budget)
        replayed = _replay_existing(
            root,
            binding,
            op,
            data,
            request,
            request_sha,
            history,
            budget,
            backend=backend,
            directory=directory,
        )
        if replayed is not None:
            return replayed
        if len(history) != expected:
            raise ValueError("prediction CAS conflict")
        payload = _payload(root, binding, op, data, history, budget)
        if op == "checkpoint" and payload.get("status") not in {"checked", "stale"}:
            return payload
        if op == "checkpoint" and "prediction_version" not in payload:
            return payload
        row = {"schema": SCHEMA, "revision": len(history) + 1, "binding": binding,
               "operation": op, "request_id": request, "request_sha256": request_sha,
               "previous_sha256": history[-1]["sha256"] if history else None,
               "payload": payload, "persisted": True, "business_authority": False}
        row["sha256"] = digest(row)
        raw = canonical_bytes(row)
        filename = f"{row['revision']:08d}-{digest(request)}.json"
        if backend == "windows":
            if not budget.publishable():
                raise ValueError("late prediction publication")
            directory.publish(filename, raw)
            return row
        _publish_posix(directory, filename, raw, budget)
        return row


def prompt_guidance(mapping: str | None, *, executable: str, entry: str) -> str:
    if not mapping:
        return ""
    # Instructions point to a pull API. They do not claim an Agent actually used it.
    import shlex
    execution_method_prompt = _load_sibling("execution_method").execution_method_prompt
    value = ("\n可选：" + mapping + " binding；"
             + shlex.quote(executable) + " -B " + shlex.quote(entry)
             + " query checkpoint --root <worktree> --input-json <参数>。"
             "同入口query verification-plan；record checkpoint或judgment。范围≠完成。\n")
    # Do not cut a command or path halfway. Very long installations fall back to
    # the existing instruction, without injecting an unusable partial command.
    return value if len(value) + len(execution_method_prompt()) < 1500 else ""
