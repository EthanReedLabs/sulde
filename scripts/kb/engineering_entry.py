#!/usr/bin/env python3
"""Thin engineering query/record entry. No business execution authority."""
from __future__ import annotations

import sys
sys.dont_write_bytecode = True
import time
import argparse
import hashlib
import importlib
import importlib.util
import json
import os
from pathlib import Path
from platform_runtime import PlatformUnavailable, platform_profile

from engineering_contract import (
    EvaluationBudget, QUERY_OPERATIONS, RECORD_OPERATIONS, canonical_bytes,
    digest, make_view, source_ref,
    normalize_sources, _token, task_binding,
)

try:
    from sulde.advisory import worker_brief as _worker_brief_mod
except ImportError:
    _wb_path = Path(__file__).resolve().parents[2] / "sulde/advisory/worker_brief.py"
    _wb_spec = importlib.util.spec_from_file_location("sulde.advisory.worker_brief", _wb_path)
    if _wb_spec is None or _wb_spec.loader is None:
        raise ImportError(f"cannot load sulde.advisory.worker_brief: {_wb_path}")
    _worker_brief_mod = importlib.util.module_from_spec(_wb_spec)
    sys.modules[_wb_spec.name] = _worker_brief_mod
    _wb_spec.loader.exec_module(_worker_brief_mod)

AVAILABLE_QUERY = {"describe", "context", "checkpoint", "requirements", "closeout", "verification-plan", "receipt", "assistance", "diagnosis", "issues", "worker-brief"}
AVAILABLE_RECORD = {"requirements", "prepare-handoff", "context-refresh", "prediction", "checkpoint", "judgment", "feedback-outcome", "goal-feedback", "issue", "issue-delivery", "issue-disposition"}


class _ObservationLimit(ValueError):
    """A known budget failure, not a guess based on an unrelated exception."""
    def __init__(self, budget: EvaluationBudget, stage: str):
        super().__init__("observation budget exhausted")
        self.reason = (budget.reason if budget.reason in {
            "deadline_exhausted", "capacity_exhausted", "observation_cancelled",
        } else "budget_exhausted")
        self.stage = stage


class _RequestFailure(ValueError):
    """A failure of a specific entry precondition, without private input text."""
    def __init__(self, reason: str, stage: str, recovery: str):
        super().__init__(reason)
        self.reason, self.stage, self.recovery = reason, stage, recovery


class _OperationFailure(ValueError):
    """Locate an evaluation failure without guessing what caused it."""
    def __init__(self, error: Exception, operation: str):
        super().__init__(type(error).__name__)
        self.error_type, self.operation = type(error).__name__, operation


def _load_sibling(name: str):
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name != name or name in sys.modules:
            raise
        loader = sys.modules.get("sulde.loader") or importlib.import_module("sulde.loader")
        return loader.load_module(Path(__file__).resolve().with_name(f"{name}.py"), name=name)


def describe(*, producer: dict, sources: list[dict]) -> dict:
    """Pure capability projection: complete only for this enumerated capability list."""
    operations = {
        "query": {op: "available" if op in AVAILABLE_QUERY else "unsupported" for op in QUERY_OPERATIONS},
        "record": {op: "available" if op in AVAILABLE_RECORD else "unsupported" for op in RECORD_OPERATIONS},
    }
    # Implementation declarations are not observations of a caller, running
    # adapter, writable project or Agent behavior. Keep those scopes separate.
    capabilities = {
        name: {"support": support, "availability": availability,
               "evidence_level": "declared", "scope": scope,
               "source_sha256": producer["code_sha256"], "reason": reason}
        for name, support, availability, scope, reason in (
            ("file_guidance", "supported", "ready", "distributed-method", "adherence_unobserved"),
            ("engineering_query", "supported", "ready", "listed-core-operations", "sources_checked_per_query"),
            ("engineering_record", "supported", "ready", "listed-task-local-operations", "target_and_permissions_checked_per_record"),
            ("review_checks", "supported", "ready", "diagnosis-and-opt-in-verification-plan",
             "source_bound_questions_not_semantic_verification"),
            ("host_observation", "unknown", "unavailable", "current-host", "current_host_delivery_unobserved"),
            ("managed_cli", "supported", "unavailable", "cli-jsonl-v1", "explicit_adapter_config_and_preflight_required"),
            ("external_business_tools", "unknown", "unavailable", "caller-host", "not_discovered_or_invoked_by_describe"),
            ("generic_memory_annotation", "unsupported", "unavailable", "generic-client", "legacy_memory_source_contract_unchanged"),
        )
    }
    platform = platform_profile()
    return make_view(
        producer=producer, evaluation_id="describe",
        input_sha256=digest({"operations": operations, "producer": producer, "platform": platform}),
        sources=sources, coverage="complete", diagnostics=[],
        payload={"schema": "sulde-engineering-capabilities-v1", "operations": operations,
                 "phase": "evidence-closeout", "persisted": False, "business_authority": False,
                 "coverage_scope": "declared-operation-availability",
                 "mcp_wired": True, "runtime_observer_wired": True,
                 "capabilities": capabilities, "platform": platform,
                 "host_operations": {"parameters": {"guide": "operations"},
                     "scope": "adapter-declarations-on-request", "current_host_verified": False},
                 "observed_identity": {"host": "unknown", "model": "unknown"},
                 "availability_scope": "implementation-not-current-host-or-business-result",
                 "agent_behavior_verified": False},
    )


def _identity(budget: EvaluationBudget) -> tuple[dict, list[dict]]:
    sources = []
    runtime_root = Path(__file__).resolve().parents[2]
    names = ["scripts/kb/" + name for name in ("engineering_contract.py", "engineering_entry.py",
             "requirement_evidence.py", "goal_feedback.py", "task_closeout.py", "verification_plan.py", "task_context.py", "prediction_checkpoint.py", "runtime_adapters.py", "host_capabilities.py", "execution_assistance.py", "execution_method.py", "diagnostic_chain.py", "reuse_languages.py", "task_issues.py", "platform_runtime.py", "process_lifecycle.py", "execution_backend.py", "pipe_readiness.py")]
    names += ["spec/" + name for name in ("requirement-evidence.md", "task-closeout.md", "verification-plan.md", "task-context.md", "prediction-checkpoint.md", "execution-assistance.md", "task-authoring.md")]
    for name in names:
        # Fixed own implementation files, never caller-controlled project paths.
        path = runtime_root / name
        with path.open("rb") as stream:
            maximum = budget.remaining["read_bytes"]
            content = stream.read(maximum + 1)
        if not budget.reserve(paths=1, references=1, read_bytes=len(content)):
            raise _ObservationLimit(budget, "implementation_identity")
        sources.append(source_ref(root_alias="runtime", path=name,
                                  schema="python-source", role="implementation",
                                  availability="available", sha256=hashlib.sha256(content).hexdigest()))
    sources = normalize_sources(sources)
    return ({"id": "engineering_entry", "schema": "sulde-engineering-capabilities-v1",
             "generatorVersion": "1", "code_sha256": digest(sources)}, sources)


def _local_binding(root: Path, seed: dict, request_id: str, budget: EvaluationBudget) -> dict:
    """Recoverable first-request identity; not a native session or permission."""
    re_mod = _load_sibling("requirement_evidence")
    workspace_key = re_mod.workspace_key
    git_read = _load_sibling("task_context").git_read
    fields = {"schema", "caller_instance", "adapter", "task_version", "definition_sha256"}
    if type(seed) is not dict or set(seed) != fields or seed["schema"] != "sulde-local-task-v1":
        raise ValueError("invalid local task seed")
    _token(request_id)
    root = root.absolute()
    with re_mod.open_directory(root):
        pass
    # Do not let an inherited Git override silently bind a different project.
    if any(os.environ.get(k) for k in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE")):
        raise ValueError("ambiguous local project identity")
    project_root = root
    for directory in (root, *root.parents):
        try:
            (directory / ".git").lstat()
        except FileNotFoundError:
            continue
        common = git_read(root, ["rev-parse", "--path-format=absolute", "--git-common-dir"], budget)
        project_root = Path(os.fsdecode(common.rstrip(b"\n")))
        if not project_root.is_absolute():
            raise ValueError("Git project identity is not absolute")
        with re_mod.open_directory(project_root):
            pass
        break
    namespace = {"schema": seed["schema"], "workspace_key": workspace_key(root),
                 "project_key": workspace_key(project_root), "seed": seed, "request_id": request_id}
    return task_binding(project_key=namespace["project_key"], workspace_key=namespace["workspace_key"],
                        task_id="local-" + digest(namespace), **{k: seed[k] for k in fields - {"schema"}})


def _usage(root: Path, binding: dict, params: dict, budget: EvaluationBudget) -> dict:
    """Read one explicit task's originals, never infer adoption from delivery."""
    re_mod = _load_sibling("requirement_evidence")
    assess = _load_sibling("task_closeout").assess
    if set(params) - {"binding", "local_task", "request_id"}:
        raise ValueError("usage requires only an explicit task identity")
    re_mod.identity(binding)
    history = re_mod.receipts(root, binding, budget)
    requested = params.get("request_id")
    if requested is not None:
        _token(requested)
    present = bool(history) and (requested is None or any(r["request_id"] == requested for r in history))
    result = {"scope": "explicit-task-requirements-and-closeout", "status": "recorded" if present else "not_recorded",
              "persisted": False, "agent_behavior_verified": False, "semantic_verification": "not_inferred"}
    if not present:
        return result
    definitions = [r["payload"] for r in history if r["operation"] == "requirements"]
    result.update(receipt_count=len(history), latest_receipt_sha256=history[-1]["sha256"],
                  requirements_recorded=bool(definitions))
    if definitions:
        view = re_mod.project(root, definitions[-1], budget, history=history)
        closeout = assess(view)
        result.update(requirement_count=len(view["requirements"]),
            requirements=[{"id": r["id"], "assessment": r["assessment"]} for r in view["requirements"]],
            closeout={k: closeout[k] for k in ("status", "remaining", "accepted")})
    return result


def evaluate(action: str, operation: str, parameters: dict | None = None, *,
             root: Path | None = None, budget: EvaluationBudget | None = None) -> dict:
    """One fresh shared budget per call, including persistent MCP servers."""
    budget = budget or EvaluationBudget(time.monotonic() + (5 if operation == "context-refresh" else 1 if operation in {"prediction", "checkpoint", "judgment", "feedback-outcome", "verification-plan"} else .5))
    params = {} if parameters is None else parameters
    if type(params) is not dict:
        raise _RequestFailure("parameters_object_required", "request",
                              "provide-object-parameters-for-this-operation")
    canonical_bytes(params)
    available = AVAILABLE_QUERY if action == "query" else AVAILABLE_RECORD if action == "record" else set()
    if operation not in available:
        return {"schema": "sulde-engineering-error-v1", "status": "unsupported",
                "action": action, "operation": operation, "persisted": False, "business_authority": False}
    producer, sources = _identity(budget)
    if action == "query" and operation == "describe" and "guide" in params:
        if (set(params) != {"guide"} or type(params["guide"]) is not str
                or params["guide"] not in {"execution", "operations"}):
            raise _RequestFailure("unsupported_guide_request", "request",
                                  "request-a-listed-guide-without-task-parameters")
        view = describe(producer=producer, sources=sources)
        if params["guide"] == "execution":
            text = _load_sibling("execution_method").execution_method_reference()
            detail = {"text": text, "sha256": hashlib.sha256(text.encode()).hexdigest()}
            names = {"scripts/kb/execution_method.py", "spec/task-authoring.md"}
        else:
            op_caps = _load_sibling("host_capabilities").operation_capabilities
            operations = {provider: op_caps(provider)
                for provider in ("codex", "claude", "agy", "adapter:cli-jsonl-v1")}
            detail = {"operations": operations, "sha256": digest(operations)}
            names = {"scripts/kb/host_capabilities.py"}
        view["payload"]["guide"] = {"topic": params["guide"], **detail,
            "sources": [source for source in sources if source["path"] in names],
            "delivery": "reference_only", "agent_behavior_verified": False}
        view["evaluation"]["input_sha256"] = digest({"guide": params["guide"], "producer": producer})
        if not budget.reserve(output_bytes=len(canonical_bytes(view))) or not budget.publishable():
            raise _ObservationLimit(budget, "publication")
        return view
    if action == "query" and operation == "describe" and not params:
        return describe(producer=producer, sources=sources)
    if root is None:
        raise _RequestFailure("project_root_required", "project_identity",
                              "use-an-explicit-authorized-root-or-inspect-source")
    re_mod = _load_sibling("requirement_evidence")
    closeout_mod = _load_sibling("task_closeout")
    binding = params.get("binding")
    if "interactive_feedback" in params and (action != "query" or operation != "closeout"
                                             or set(params) != {"interactive_feedback"}):
        raise ValueError("interactive feedback is an exclusive read-only closeout projection")
    if "issues" in params and (action != "query" or operation != "closeout" or set(params) != {"issues"}):
        raise ValueError("issues closeout is an exclusive read-only projection")
    if "evaluation_samples" in params and (action != "query" or operation != "closeout"
                                           or set(params) != {"evaluation_samples"}):
        raise ValueError("outcome evaluation is an exclusive read-only closeout projection")
    if "issue_target" in params and (action != "query" or operation != "closeout" or binding is None):
        raise ValueError("issue composition requires explicit closeout task identity")
    if binding is not None and "local_task" in params:
        raise ValueError("choose explicit binding or local task seed, not both")
    local = binding is None and "local_task" in params and (action == "record" or operation in {"receipt", "describe"})
    if local:
        if action == "record" and operation not in {"requirements", "prediction"}:
            raise ValueError("local initialization requires requirements or prediction receipt")
        # Never mutate the caller's definition or change an existing binding.
        params = json.loads(canonical_bytes(params))
        binding = _local_binding(root, params["local_task"], params["request_id"], budget)
        params["binding"] = binding
        if operation == "requirements":
            definition = params["definition"]
            if "binding" in definition and definition["binding"] != binding:
                raise ValueError("definition identity mismatch")
            definition["binding"] = binding
    if operation == "describe":
        payload = describe(producer=producer, sources=sources)["payload"]
        payload["usage"] = _usage(root, binding, params, budget)
    elif operation in {"issues", "issue", "issue-delivery", "issue-disposition"}:
        payload = _load_sibling("task_issues").entry(action, operation, params, root=root, budget=budget)
    elif operation == "closeout" and "issues" in params:
        issues_mod = _load_sibling("task_issues")
        payload = issues_mod.closeout(issues_mod.entry("query", "issues", params["issues"], root=root, budget=budget))
    elif operation == "closeout" and "evaluation_samples" in params:
        payload = closeout_mod.evaluate_batch(root, params["evaluation_samples"], budget)
    elif operation == "diagnosis":
        diagnose = _load_sibling("diagnostic_chain").query
        try:
            payload = diagnose(root, params, budget)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, ImportError) as error:
            if isinstance(error, (_ObservationLimit, PlatformUnavailable)):
                raise
            raise _OperationFailure(error, operation) from error
    elif operation in {"context", "context-refresh"}:
        ctx = _load_sibling("task_context")
        payload = (ctx.refresh if action == "record" else ctx.query)(root, params, budget)
    elif operation == "assistance" or operation in {"feedback-outcome", "receipt"} and params.get("domain") == "assistance-v1":
        assist = _load_sibling("execution_assistance")
        if operation == "receipt":
            matches = [r for r in assist.rows(root, binding, budget) if r["request_id"] == params.get("request_id")]
            payload = {"status": "recorded" if matches else "unknown", "receipt": matches[0] if matches else None}
        else:
            payload = (assist.query if action == "query" else assist.record)(root, params, budget)
    elif operation in {"prediction", "checkpoint", "judgment", "feedback-outcome"}:
        pred = _load_sibling("prediction_checkpoint")
        if binding is None:
            payload = {"status": "unknown", "reason": "task_mapping_missing", "persisted": False}
        else:
            payload = (pred.checkpoint(root, binding, params, budget) if action == "query"
                       else pred.record(root, binding, operation, params, budget))
    elif operation == "verification-plan":
        vp = _load_sibling("verification_plan")
        payload = vp.assemble(root, params, budget)
        if params.get("reuse_mode"):
            payload["restricted_reuse"] = vp.restricted_reuse_capability(params["reuse_mode"], params.get("reuse_target", ""))
    elif operation == "worker-brief":
        payload = _worker_brief_mod.build_worker_brief(root, params, budget)
    elif action == "query" and operation == "closeout" and "interactive_feedback" in params:
        payload = _load_sibling("goal_feedback").reconcile_interactive(root, params["interactive_feedback"], budget)
    elif binding is None:
        payload = {"status": "unknown", "reason": "task_mapping_missing", "persisted": False}
    elif action == "query" and operation == "closeout" and "handoff_request_id" in params:
        if "definition" in params:
            raise ValueError("handoff reconciliation requires persisted source requirements")
        payload = closeout_mod.reconcile_handoff(root, binding, params["handoff_request_id"], budget,
                                                 boundary=params.get("boundary", "scope"))
    else:
        re_mod.identity(binding)
        if params.get("domain") == "prediction-v2" and operation == "receipt":
            history = _load_sibling("prediction_checkpoint").rows(root, binding, budget)
        else:
            history = re_mod.receipts(root, binding, budget)
        if action == "query" and operation == "receipt":
            matches = [r for r in history if r["request_id"] == params.get("request_id")]
            payload = {"status": "recorded" if matches else "unknown", "receipt": matches[0] if matches else None}
        elif action == "record" and operation in {"requirements", "goal-feedback"}:
            payload = re_mod.record(root, binding, operation, params["request_id"], params["expected_revision"],
                                    params["definition" if operation == "requirements" else "feedback"], budget)
        else:
            definitions = [r["payload"] for r in history if r["operation"] == "requirements"]
            definition = params.get("definition") or (definitions[-1] if definitions else None)
            if definition is None:
                payload = {"status": "unknown", "reason": "requirements_missing", "persisted": False}
            else:
                if re_mod.identity(definition["binding"]) != re_mod.identity(binding):
                    raise ValueError("definition identity mismatch")
                view = re_mod.project(root, definition, budget, history=history)
                if operation == "requirements":
                    payload = view
                elif operation == "closeout":
                    payload = closeout_mod.assess(view, boundary=params.get("boundary", "scope"))
                else:
                    origin = next((r["sha256"] for r in reversed(history)
                                   if r["operation"] == "requirements" and r["payload"] == definition), None)
                    handoff = closeout_mod.prepare_handoff(view, params["successor"], budget_refs=params.get("budget_refs", []),
                        unknown_effects=params.get("unknown_effects", []), definition_receipt_sha256=origin)
                    if params.get("assistance") is True:
                        handoff["assistance_budget"] = _load_sibling("execution_assistance").continuation_budget(root, binding, budget)
                    payload = re_mod.record(root, binding, operation, params["request_id"], params["expected_revision"], handoff, budget)
    if "issue_target" in params:
        issues_mod = _load_sibling("task_issues")
        target = params["issue_target"]
        if (target.get("task_key") != hashlib.sha256(binding["task_id"].encode()).hexdigest()
                or target.get("task_version_key") != hashlib.sha256(binding["task_version"].encode()).hexdigest()
                or target.get("adapter") != binding["adapter"]):
            raise ValueError("issue closeout belongs to another task")
        payload = issues_mod.compose_closeout(payload, issues_mod.entry("query", "issues", {"target": target, "binding": binding}, root=root, budget=budget))
    closeout_detail = payload.get("schema") == "sulde-task-closeout-v1" and "completion_boundary" in payload
    result = make_view(producer=producer, evaluation_id=operation, input_sha256=digest(params),
                       sources=sources, payload={} if closeout_detail else payload,
                       coverage=payload.get("coverage", "unknown"), binding=binding)
    if closeout_detail:
        result = closeout_mod.fit_view(result, payload, max_bytes=min(65536, budget.remaining["output_bytes"]))
    if local:
        result["task_identity"] = {"schema": "sulde-local-task-identity-v1", "identity_source": "local",
                                   "native_session": None, "initial_request_id": params["request_id"]}
    if not budget.reserve(output_bytes=len(canonical_bytes(result))) or not budget.publishable():
        raise _ObservationLimit(budget, "publication")
    return result


def safe_evaluate(*args, **kwargs) -> dict:
    action = args[0] if args else kwargs.get("action")
    operation = args[1] if len(args) > 1 else kwargs.get("operation")
    try:
        return evaluate(*args, **kwargs)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, ImportError) as error:
        result = {"schema": "sulde-engineering-error-v1", "status": "unavailable",
                "reason": "ValueError" if isinstance(error, _ObservationLimit) else type(error).__name__,
                "persisted": "unknown" if action == "record" else False,
                "recovery": "query-receipt-before-retry" if action == "record" else None,
                "business_authority": False}
        if action == "record" and operation in {"issue", "issue-delivery", "issue-disposition"}:
            result["recovery"] = "query-issues-before-retry"
        if isinstance(error, _ObservationLimit):
            result.update(observation_reason=error.reason, observation_stage=error.stage)
        if isinstance(error, _RequestFailure):
            result.update(reason="ValueError", request_reason=error.reason,
                          request_stage=error.stage)
            if action != "record":
                result["recovery"] = error.recovery
        if isinstance(error, _OperationFailure):
            result.update(reason=error.error_type, error_stage=error.operation,
                          recovery="review-operation-input-and-current-sources")
        if isinstance(error, PlatformUnavailable):
            result.update(reason=error.classification["reason"], platform=error.classification)
        return result


def managed_observation(root: Path, mapping: str | None, *, task_id: str | None = None) -> dict | None:
    if not mapping:
        return None
    budget = EvaluationBudget(time.monotonic() + 0.05)
    try:
        params = _load_sibling("requirement_evidence").read_json(root, mapping, budget)
        if task_id is not None and params.get("binding", {}).get("task_id") != task_id:
            raise ValueError("managed mapping belongs to another task")
        return safe_evaluate("query", "closeout", params, root=root, budget=budget)
    except (OSError, ValueError, KeyError, TypeError) as error:
        return {"status": "degraded", "reason": type(error).__name__, "business_authority": False}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    for action, operations in (("query", QUERY_OPERATIONS), ("record", RECORD_OPERATIONS)):
        command = actions.add_parser(action)
        command.add_argument("operation", choices=operations)
        command.add_argument("--root", type=Path)
        command.add_argument("--input-json", default="{}")
    args = parser.parse_args(argv)
    try:
        if len(args.input_json.encode("utf-8")) > 65536:
            raise ValueError("input byte limit")
        params = json.loads(args.input_json)
        result = safe_evaluate(args.action, args.operation, params, root=args.root)
        print(canonical_bytes(result).decode("utf-8"))
        return 2 if result.get("schema") == "sulde-engineering-error-v1" else 0
    except ValueError:
        print('{"status":"unavailable","reason":"invalid_input","business_authority":false}')
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
