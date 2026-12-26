#!/usr/bin/env python3
"""Adapt explicit D07 checks to the existing worker report; never infer completion."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import shlex
import sys
import tempfile
import time

sys.dont_write_bytecode = True
from engineering_contract import EvaluationBudget, digest, relative_path, task_binding
from requirement_evidence import FrozenReadSet, _load_sibling, open_directory, read_bytes, workspace_key
from verification_plan import EVIDENCE_SCHEMA, PLAN_SCHEMA, _publish, _snapshot, run_v3

SCHEMA = "sulde-report-evidence-v1"
LOCAL_SCHEMA = "sulde-interactive-evidence-v1"


def _read(root, path, budget):
    return read_bytes(root, relative_path(path), budget, max_bytes=4 * 1024 * 1024)


def _context(root, *, binding_path, binding_sha256, ledger_path, run_id, budget):
    if not re.fullmatch(r"run-[0-9a-f]{24}", run_id or ""):
        raise ValueError("current managed run identity unavailable")
    artifact = json.loads(_read(root, binding_path, budget))
    binding = artifact["binding"]
    stamp = root.stat()
    if (artifact.get("schema") != "sulde-guardian-execution-binding-artifact-v1"
            or binding.get("schema") != "sulde-guardian-execution-binding-v1"
            or digest(binding) != binding_sha256 or artifact.get("binding_sha256") != binding_sha256
            or binding.get("worktree") != {"path": str(root), "device": stamp.st_dev, "inode": stamp.st_ino}):
        raise ValueError("execution binding/root changed")
    first = json.loads(_read(root, ledger_path, budget).splitlines()[0])
    if (first.get("schema") != "sulde-run-event-v1" or first.get("type") != "execution.requested"
            or first.get("run_id") != run_id or first.get("execution_binding_sha256") != binding_sha256):
        raise ValueError("current run ledger/binding mismatch")
    return task_binding(project_key=workspace_key(root), workspace_key=workspace_key(root),
        task_id=binding["task_id"], task_version=binding_sha256,
        definition_sha256=binding["task_definition_sha256"], caller_instance=run_id, adapter=SCHEMA)


def _reference(root, path):
    return {"path": path.relative_to(root).as_posix(), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def _observation_context(root, context, budget):
    if "task_input" not in context:
        return _context(root, **context, budget=budget), {
            "execution_binding_sha256": context["binding_sha256"], "run_id": context["run_id"]}
    if set(context) != {"task_input"}:
        raise ValueError("choose local task or managed execution context, not both")
    _local_binding = _load_sibling("engineering_entry")._local_binding
    re_mod = _load_sibling("requirement_evidence")
    identity, receipts, validate_definition = re_mod.identity, re_mod.receipts, re_mod.validate_definition
    params = json.loads(read_bytes(root, context["task_input"], budget, max_bytes=65536))
    if type(params) is not dict or set(params) not in (
            {"binding", "request_id"}, {"local_task", "request_id"}):
        raise ValueError("local context needs an explicit requirements request")
    binding = (params["binding"] if "binding" in params else
               _local_binding(root, params["local_task"], params["request_id"], budget))
    matches = [r for r in receipts(root, binding, budget) if r["request_id"] == params["request_id"]]
    if len(matches) != 1 or matches[0]["operation"] != "requirements":
        raise ValueError("local requirements receipt unavailable")
    receipt = matches[0]
    validate_definition(receipt["payload"])
    if identity(receipt["payload"]["binding"]) != identity(binding):
        raise ValueError("local requirements identity mismatch")
    return receipt["binding"], {"kind": "local-task", "task_receipt_sha256": receipt["sha256"]}


def _referenced(root, reference, budget):
    raw = _read(root, reference["path"], budget)
    if hashlib.sha256(raw).hexdigest() != reference["sha256"]:
        raise ValueError("evidence reference changed")
    return raw


def execute(root: Path, *, inputs: list[str], argv: list[str], timeout=30, adapter="exit-only", **context) -> dict:
    """One requested check through the existing producer; no implicit retry or reuse."""
    root = root.resolve(strict=True)
    binding, capture = _observation_context(root, context, EvaluationBudget(time.monotonic() + 5))
    local = "task_input" in context
    if adapter not in ({"exit-only", "unittest"} if local else {"exit-only"}):
        raise ValueError("unsupported report evidence adapter")
    if type(argv) is not list or not argv or any(type(arg) is not str or not arg or "\0" in arg for arg in argv):
        raise ValueError("invalid explicit argv")
    # Only the managed legacy report uses a single-line Markdown command cell.
    if not local and any(any(c in arg for c in "`\n\r") for arg in argv):
        raise ValueError("argv cannot be represented in the v1 report")
    _snapshot(root, inputs)  # Fail before creating evidence or executing on unreadable inputs.
    parent = ".ai-workspace/engineering/checks" if local else ".codex-agent/report-evidence"
    with open_directory(root, parent, create=True, private=True):
        bundle = Path(tempfile.mkdtemp(prefix="check-", dir=root / parent))
    # This is the environment passed by run_v3, not inferred child dependencies.
    environment = {"scope": "launch-environment-not-child-toolchain",
                   "sha256": digest({**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})}
    plan = {"schema": PLAN_SCHEMA, "binding": binding, "argv": argv,
            "inputs": sorted(set(inputs)), "timeout_seconds": timeout, "adapter": adapter,
            "report_context": {**capture, "environment": environment}}
    _publish(bundle / "plan.json", plan)
    _returncode, row = run_v3(plan, root=root, evidence_dir=bundle)
    receipt_path = bundle / "receipt.json"
    _publish(receipt_path, {"schema": LOCAL_SCHEMA if local else SCHEMA, "plan": _reference(root, bundle / "plan.json"),
        "evidence": _reference(root, bundle / row["run_id"] / "evidence.json")})
    result = project(root, receipt_path.relative_to(root).as_posix(), **context)
    result["execution_count_increment"] = 0 if row.get("diagnostic") == "spawn_failed" else 1
    return result


def project(root: Path, receipt: str, **context) -> dict:
    """Read-only replay from pinned producer facts, with current declared input checks."""
    root = root.resolve(strict=True)
    budget = EvaluationBudget(time.monotonic() + 5)
    # The run ledger may grow during projection: only its fixed requested identity
    # matters. Do not make unrelated monitor appends invalidate the read set.
    binding, expected_context = _observation_context(root, context, budget)
    local = "task_input" in context
    with FrozenReadSet(budget) as reads:
        manifest = json.loads(_read(root, receipt, budget))
        if manifest.get("schema") != (LOCAL_SCHEMA if local else SCHEMA):
            raise ValueError("unsupported report evidence")
        plan = json.loads(_referenced(root, manifest["plan"], budget))
        row = json.loads(_referenced(root, manifest["evidence"], budget))
        if (plan.get("schema") != PLAN_SCHEMA or row.get("schema") != EVIDENCE_SCHEMA
                or plan.get("binding") != binding or row.get("binding") != binding
                or row.get("plan_sha256") != digest(plan)
                or row.get("command_sha256") != digest(plan["argv"])
                or plan.get("adapter") not in ({"exit-only", "unittest"} if local else {"exit-only"})
                or row.get("adapter") != plan.get("adapter")
                or plan.get("cwd", ".") != "." or row.get("cwd") != "."):
            raise ValueError("plan/evidence/current run mismatch")
        capture = plan["report_context"]
        environment = capture["environment"]
        if ({k: v for k, v in capture.items() if k != "environment"} != expected_context
                or environment.get("scope") != "launch-environment-not-child-toolchain"
                or not re.fullmatch(r"[0-9a-f]{64}", environment.get("sha256", ""))):
            raise ValueError("report observation missing or mismatched")
        _referenced(root, row["log"], budget)
        passed = (row.get("status") == "passed" and row.get("complete") is True
                  and row.get("input_stable") is True and type(row.get("exit_code")) is int
                  and row["exit_code"] == 0 and row.get("diagnostic") is None)
        if passed:
            observed = [{"path": p, "sha256": hashlib.sha256(_read(root, p, budget)).hexdigest()}
                        for p in sorted(set(plan["inputs"]))]
            if not observed or observed != row["inputs"]:
                raise ValueError("declared input changed since execution")
        if reads.finish()["changed_domains"]:
            raise ValueError("evidence changed during projection")
    if _observation_context(root, context, budget) != (binding, expected_context):
        raise ValueError("current run changed during projection")
    command = shlex.join(plan["argv"])
    if local:
        return {"schema": LOCAL_SCHEMA, "status": "ready" if passed else "not_passed",
                "binding": binding, "task_receipt_sha256": expected_context["task_receipt_sha256"],
                "receipt": receipt, "evidence": manifest["evidence"], "report_line": None,
                "execution_status": row["status"], "exit_code": row["exit_code"],
                "diagnostic": row.get("diagnostic"), "argv": plan["argv"], "command": command,
                "adapter": row["adapter"], "case_coverage": row.get("case_coverage", "unknown"),
                "case_count": row.get("case_count"), "execution_count_increment": 0,
                "count": 0 if row.get("diagnostic") == "spawn_failed" else 1,
                "count_unit": "command-execution", "input_closure": "declared-not-proven",
                "semantic_verification": "not_inferred", "business_authority": False, "accepted": False}
    line = None
    status = "not_passed"
    format_failures = []
    if passed:
        line = (f"✅ 命令执行：`{command}`，exit 0；输出见 {row['log']['path']}；"
                f"candidate_sha256={digest(row['inputs'])}；"
                f"execution_binding_sha256={context['binding_sha256']}；"
                f"environment_sha256={environment['sha256']}；"
                f"command_sha256={hashlib.sha256(command.encode('utf-8')).hexdigest()}；count=1")
        try:
            # The unchanged consumer decides representability, not a second regex
            # implementation. This import performs no provider launch or replay.
            try:
                from sulde.loader import load_module as _load_module
            except ImportError:
                _load_sibling("sulde_paths")
                from sulde.loader import load_module as _load_module
            consumer = _load_module(Path(__file__).with_name("agent-runtime.py"))
            contract = consumer.report_contract_for_brief("")
            contract.update(execution_binding_sha256=context["binding_sha256"], enforce_current_execution_binding=True)
            report = consumer.report_template(contract).replace(contract["evidence_schema"], line)
            verdict = consumer.task_report_verdict(report, contract)
            format_failures = verdict["failures"]
            status = "ready" if verdict["passed"] else "unrepresentable"
        except Exception as error:
            status = "unavailable"
            format_failures = ["report parser unavailable: " + type(error).__name__]
        if status != "ready":
            line = None
    return {"schema": SCHEMA, "status": status, "report_line": line,
            "report_format_failures": format_failures,
            "receipt": receipt, "execution_status": row["status"], "exit_code": row["exit_code"],
            "diagnostic": row.get("diagnostic"), "argv": plan["argv"], "command": command,
            "execution_count_increment": 0,
            "count": 1, "count_unit": "command-execution", "input_closure": "declared-not-proven",
            "semantic_verification": "not_inferred", "environment_scope": environment["scope"]}


def prompt_guidance(root, *, binding_path, binding_sha256, ledger_path, executable) -> str:
    command = shlex.join([executable, "-B", str(Path(__file__).resolve()), "--root", str(root),
                         "--binding", binding_path, "--binding-sha256", binding_sha256, "--ledger", ledger_path])
    return ("\n可选报告证据助手（原 v1 校验不变）：只用于接下来本就需要执行的已授权检查。\n"
            f"报告助手前缀：{command}\n"
            "在前缀后加 run --input <文件>（可重复，所有检查保持同一声明输入集合）"
            " --timeout <检查预算秒> -- <实际 argv>，执行一次并返回 report_line 和 receipt。"
            "原样使用 report_line；业务结论和用例数量另行如实说明，count=1 仅指一次命令。"
            "用前缀加 show <receipt> 只读回显；不为了补字段重跑已验证检查。"
            "输入集合未证明依赖闭合，环境仅代表启动环境；非零、缺失或漂移不会生成通过行。"
            "助手缺失不阻断普通任务，不提供额外权限、不自动重试。\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--binding")
    parser.add_argument("--binding-sha256")
    parser.add_argument("--ledger")
    parser.add_argument("--task-input", help="relative query-receipt input for a local requirements task")
    sub = parser.add_subparsers(dest="action", required=True)
    run = sub.add_parser("run", help="execute one already-authorized local check")
    run.add_argument("--input", action="append", required=True)
    run.add_argument("--timeout", type=float, default=30)
    run.add_argument("--adapter", choices=("exit-only", "unittest"), default="exit-only")
    run.add_argument("argv", nargs=argparse.REMAINDER)
    show = sub.add_parser("show", help="read existing evidence without executing")
    show.add_argument("receipt")
    args = parser.parse_args()
    if args.task_input:
        if any((args.binding, args.binding_sha256, args.ledger)):
            parser.error("--task-input cannot be combined with managed binding options")
        context = dict(task_input=args.task_input)
    else:
        if not all((args.binding, args.binding_sha256, args.ledger)):
            parser.error("provide --task-input or all managed binding options")
        context = dict(binding_path=args.binding, binding_sha256=args.binding_sha256,
                       ledger_path=args.ledger, run_id=os.environ.get("SULDE_MANAGED_RUN_ID"))
    try:
        if args.action == "run":
            argv = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
            result = execute(args.root, inputs=args.input, argv=argv, timeout=args.timeout, adapter=args.adapter, **context)
        else:
            result = project(args.root, args.receipt, **context)
    except (OSError, ValueError, KeyError, TypeError, IndexError) as error:
        print(json.dumps({"schema": LOCAL_SCHEMA if args.task_input else SCHEMA, "status": "unavailable", "report_line": None,
                          "reason": type(error).__name__ + ": " + str(error)}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "ready" else 1


if __name__ == "__main__":
    raise SystemExit(main())
