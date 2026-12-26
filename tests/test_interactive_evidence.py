"""Ordinary non-Git tasks: real checks and immutable receipts, no model or business calls."""
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(os.environ.get("SULDE_ENGINEERING_SOURCE_ROOT", str(Path(__file__).resolve().parents[1]))).resolve()
sys.path.insert(0, str(ROOT / "scripts/kb"))
import engineering_entry as entry
import report_evidence as reports
import requirement_evidence as requirements
from engineering_contract import EvaluationBudget, digest


def budget():
    return EvaluationBudget(time.monotonic() + 5)


class Fixture(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.put("SPEC.md", "Value equals two.\n")
        self.put("value.py", "VALUE = 2\n")
        self.put("test_value.py", "import unittest\nfrom value import VALUE\n"
                 "class Value(unittest.TestCase):\n def test_value(self): self.assertEqual(VALUE, 2)\n")
        self.seed = {"schema": "sulde-local-task-v1", "caller_instance": "interactive-caller",
                     "adapter": "generic-cli", "task_version": "1", "definition_sha256": digest("value task")}
        self.definition = {"requirements": [{"id": "R1", "version": "1", "required": True,
            "scope": "unit assertion", "description": "Value equals two", "source": self.ref("SPEC.md")}],
            "associations": []}
        first = self.call("record", "requirements", {"local_task": self.seed, "request_id": "init",
            "expected_revision": 0, "definition": self.definition})
        self.binding = first["binding"]
        self.definition["binding"] = self.binding
        self.put("context.json", json.dumps({"local_task": self.seed, "request_id": "init"}))

    def put(self, path, content):
        (self.root / path).write_text(content, encoding="utf-8")

    def ref(self, path):
        return {"path": path, "sha256": hashlib.sha256((self.root / path).read_bytes()).hexdigest()}

    def files(self):
        return {p.relative_to(self.root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in self.root.rglob("*") if p.is_file()}

    def call(self, action, operation, params):
        return entry.evaluate(action, operation, params, root=self.root, budget=budget())

    def execute(self, adapter="unittest", argv=None, **options):
        return reports.execute(self.root, task_input="context.json", inputs=["SPEC.md", "value.py", "test_value.py"],
            argv=argv or [sys.executable, "-m", "unittest", "test_value"], adapter=adapter, **options)

    def associate(self, result, definition=None):
        definition = copy.deepcopy(definition or self.definition)
        definition["associations"].append({**result["evidence"], "requirement_id": "R1", "requirement_version": "1",
            "case_id": "test_value.Value.test_value", "assertion": {"method": "assertEqual", "expected_sha256": digest(2)}})
        history = requirements.receipts(self.root, self.binding, budget())
        self.call("record", "requirements", {"binding": self.binding, "request_id": "associate-" + str(len(history)),
            "expected_revision": len(history), "definition": definition})
        return definition

    def handoff(self):
        return self.call("record", "prepare-handoff", {"binding": self.binding, "request_id": "handoff",
            "expected_revision": 1, "successor": {"task_id": "next", "slug": "next",
                "output": "next.report.md", "request_id": "next-init"}, "unknown_effects": ["still-unknown"]})["payload"]

    def reconcile(self, **extra):
        return self.call("query", "closeout", {"binding": self.binding, "handoff_request_id": "handoff", **extra})["payload"]


class NormalControls(Fixture):
    def test_local_multiline_argv_is_not_constrained_by_managed_report_format(self):
        result = self.execute("exit-only", [sys.executable, "-c", "print('`literal`')\nprint('ok')"])
        self.assertEqual(result["status"], "ready")
        self.assertIsNone(result["report_line"])

    def test_actual_unittest_to_explicit_d03_association_and_readonly_show(self):
        result = self.execute()
        self.assertEqual(result["status"], "ready", result)
        self.assertEqual(result["execution_count_increment"], 1)
        self.assertEqual(result["case_count"], 1)
        self.assertEqual(result["binding"], self.binding)
        self.assertIsNone(result["report_line"])
        self.assertNotIn("execution_binding_sha256", result)
        self.assertFalse((self.root / ".git").exists())
        self.assertFalse((self.root / ".codex-agent").exists())
        before = self.files()
        with mock.patch("subprocess.Popen", side_effect=AssertionError("show executed")):
            replay = reports.project(self.root, result["receipt"], task_input="context.json")
        self.assertEqual(replay["execution_count_increment"], 0)
        self.assertEqual(before, self.files())
        self.assertEqual(self.call("query", "closeout", {"binding": self.binding})["payload"]["status"], "unverified")
        self.associate(result)
        self.assertEqual(self.call("query", "closeout", {"binding": self.binding})["payload"]["status"], "complete")

    def test_explicit_binding_context_matches_recoverable_seed(self):
        result = self.execute()
        self.put("context.json", json.dumps({"binding": self.binding, "request_id": "init"}))
        replay = reports.project(self.root, result["receipt"], task_input="context.json")
        self.assertEqual(result["task_receipt_sha256"], replay["task_receipt_sha256"])

    def test_handoff_later_evidence_resolves_old_todo_without_rewriting_history(self):
        handoff = self.handoff()
        self.assertEqual(self.reconcile()["handoff_reconciliation"]["still_remaining"], ["R1"])
        result = self.execute()
        self.associate(result)
        before = self.files()
        with mock.patch("subprocess.Popen", side_effect=AssertionError("query executed")):
            current = self.reconcile()
        delta = current["handoff_reconciliation"]
        self.assertEqual(current["status"], "complete")
        self.assertEqual(delta["resolved_since_handoff"], ["R1"])
        self.assertEqual(delta["previous_remaining"], ["R1"])
        self.assertEqual(delta["unknown_effects"], [{"id": "still-unknown", "action": "inspect-before-retry"}])
        self.assertFalse(delta["authority_transferred"])
        self.assertFalse(current["accepted"])
        self.assertEqual(before, self.files())
        self.assertEqual(requirements.receipts(self.root, self.binding, budget())[1], handoff)


class UsageTests(Fixture):
    def usage(self, params=None):
        return self.call("query", "describe", params or {"binding": self.binding})["payload"]

    def test_recorded_task_is_not_mistaken_for_verified_behavior(self):
        payload = self.usage()
        self.assertEqual(payload["usage"]["status"], "recorded")
        self.assertEqual(payload["usage"]["requirement_count"], 1)
        self.assertEqual(payload["usage"]["closeout"]["status"], "unverified")
        self.assertFalse(payload["agent_behavior_verified"])
        self.assertFalse(payload["usage"]["agent_behavior_verified"])
        before = self.files()
        with mock.patch.object(requirements, "record", side_effect=AssertionError("query wrote")):
            by_seed = self.usage({"local_task": self.seed, "request_id": "init"})
        self.assertEqual(by_seed, payload)
        self.assertEqual(self.files(), before)

    def test_actual_result_and_source_change_are_reflected_without_reexecution(self):
        result = self.execute()
        self.associate(result)
        before = self.files()
        with mock.patch("subprocess.Popen", side_effect=AssertionError("query executed")):
            payload = self.usage()
        self.assertEqual(payload["usage"]["closeout"]["status"], "complete")
        self.assertFalse(payload["usage"]["closeout"]["accepted"])
        self.assertEqual(self.files(), before)
        self.put("SPEC.md", "Requirement changed\n")
        self.assertEqual(self.usage()["usage"]["closeout"]["status"], "unverified")

    def test_missing_request_and_other_task_never_borrow_usage(self):
        before = self.files()
        for params in ({"binding": self.binding, "request_id": "missing"},
                       {"local_task": {**self.seed, "caller_instance": "other"}, "request_id": "init"}):
            value = self.usage(params)["usage"]
            self.assertEqual(value["status"], "not_recorded")
            self.assertNotIn("receipt_count", value)
        self.assertEqual(self.files(), before)
        other = {**self.binding, "workspace_key": "other"}
        with self.assertRaises(ValueError):
            self.usage({"binding": other})

    def test_corruption_and_extra_parameters_never_look_like_no_data(self):
        params = {"binding": self.binding, "scan_other_tasks": True}
        with self.assertRaises(ValueError):
            self.usage(params)
        path = next((self.root / ".ai-workspace/engineering").rglob("*.json"))
        path.write_text("{broken", encoding="utf-8")
        before = self.files()
        response = entry.safe_evaluate("query", "describe", {"binding": self.binding}, root=self.root, budget=budget())
        self.assertEqual(response["status"], "unavailable")
        self.assertFalse(response["persisted"])
        self.assertEqual(self.files(), before)

    def test_cli_and_actual_mcp_read_same_task_with_existing_root_boundary(self):
        params = {"local_task": self.seed, "request_id": "init"}
        before = self.files()
        cli = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/kb/engineering_entry.py"),
            "query", "describe", "--root", str(self.root), "--input-json", json.dumps(params)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
        self.assertEqual(cli.returncode, 0, cli.stderr)
        for configured in ([], [str(self.root)]):
            messages = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                    "name": "engineering_query", "arguments": {"operation": "describe",
                        "root": str(self.root), "parameters": params}}}]
            result = subprocess.run([sys.executable, "-B", str(ROOT / "tools/kb-mcp/server.py")],
                input="".join(json.dumps(m) + "\n" for m in messages),
                env={**os.environ, "SULDE_ENGINEERING_ROOTS": json.dumps(configured),
                     "SULDE_MCP_OBSERVE_INITIALIZE": "0"},
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            response = [json.loads(line) for line in result.stdout.splitlines()][-1]["result"]
            observed = json.loads(response["content"][0]["text"])
            if configured:
                self.assertFalse(response["isError"])
                self.assertEqual(observed["payload"]["usage"], json.loads(cli.stdout)["payload"]["usage"])
            else:
                self.assertTrue(response["isError"])
                self.assertEqual(observed["reason"], "project_root_not_configured")
        self.assertEqual(self.files(), before)


class BoundaryTests(Fixture):
    def test_missing_or_other_task_never_executes_or_creates_evidence(self):
        for params in ({"local_task": self.seed, "request_id": "missing"},
                       {"local_task": {**self.seed, "caller_instance": "other"}, "request_id": "init"},
                       {"binding": {**self.binding, "workspace_key": "other"}, "request_id": "init"}):
            self.put("context.json", json.dumps(params))
            before = self.files()
            with mock.patch("subprocess.Popen", side_effect=AssertionError("invalid context executed")):
                with self.assertRaises(ValueError):
                    self.execute()
            self.assertEqual(before, self.files())

    def test_failed_timeout_and_spawn_failed_never_report_success(self):
        for argv, timeout in (([sys.executable, "-c", "raise SystemExit(8)"], 5),
                              ([sys.executable, "-c", "import time; time.sleep(2)"], .05),
                              ([str(self.root / "absent-executable")], 5)):
            result = self.execute("exit-only", argv, timeout=timeout)
            self.assertEqual(result["status"], "not_passed")
            self.assertIsNone(result["report_line"])
            self.assertEqual(result["count"], 0 if result["diagnostic"] == "spawn_failed" else 1)

    def test_valid_other_task_cannot_replay_this_task_evidence(self):
        result = self.execute()
        other = self.call("record", "requirements", {"local_task": {**self.seed, "caller_instance": "other"},
            "request_id": "other-init", "expected_revision": 0,
            "definition": {k: v for k, v in self.definition.items() if k != "binding"}})
        self.put("context.json", json.dumps({"binding": other["binding"], "request_id": "other-init"}))
        with self.assertRaisesRegex(ValueError, "plan/evidence/current run mismatch"):
            reports.project(self.root, result["receipt"], task_input="context.json")

    def test_new_failure_cannot_reuse_old_success_for_closeout(self):
        self.handoff()
        definition = self.associate(self.execute())
        self.put("value.py", "VALUE = 3\n")
        failed = self.execute()
        self.assertEqual(failed["status"], "not_passed")
        self.associate(failed, definition)
        result = self.reconcile()
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["handoff_reconciliation"]["resolved_since_handoff"], [])
        self.assertEqual(result["handoff_reconciliation"]["still_remaining"], ["R1"])

    def test_drift_during_reconciliation_does_not_publish_old_green(self):
        self.handoff()
        self.associate(self.execute())
        project = requirements.project
        def concurrent_change(*args):
            result = project(*args)
            self.put("SPEC.md", "Concurrent edit after project checks")
            return result
        with mock.patch.object(requirements, "project", side_effect=concurrent_change):
            with self.assertRaisesRegex(ValueError, "changed during handoff reconciliation"):
                self.reconcile()

    def test_exit_zero_and_old_reports_cannot_support_requirement(self):
        result = self.execute("exit-only", [sys.executable, "-c", "print('99 tests passed')"])
        definition = self.associate(result)
        self.assertEqual(self.call("query", "closeout", {"binding": self.binding})["payload"]["status"], "unverified")
        self.put("old.json", json.dumps({"schema": "report", "status": "passed", "tests": 99}))
        definition["associations"][0].update(self.ref("old.json"))
        self.assertEqual(requirements.project(self.root, definition, budget())["requirements"][0]["assessment"], "unverified")
        with self.assertRaises(ValueError):
            reports.project(self.root, "old.json", task_input="context.json")

    def test_source_and_log_drift_never_produce_current_success(self):
        result = self.execute()
        self.put("value.py", "VALUE = 3\n")
        with self.assertRaisesRegex(ValueError, "input changed"):
            reports.project(self.root, result["receipt"], task_input="context.json")
        self.put("value.py", "VALUE = 2\n")
        row = json.loads((self.root / result["evidence"]["path"]).read_text(encoding="utf-8"))
        self.put(row["log"]["path"], "forged passed output")
        with self.assertRaisesRegex(ValueError, "reference changed"):
            reports.project(self.root, result["receipt"], task_input="context.json")

    def test_missing_and_symlink_context_and_receipt_fail_without_execution(self):
        result = self.execute()
        original = self.root / "context.json"
        original.rename(self.root / "original-context.json")
        original.symlink_to(self.root / "original-context.json")
        with self.assertRaises(OSError):
            reports.project(self.root, result["receipt"], task_input="context.json")
        with self.assertRaises(OSError):
            reports.project(self.root, "absent.json", task_input="original-context.json")

    def test_revision_change_or_removed_clause_not_silently_resolved(self):
        self.handoff()
        changed = copy.deepcopy(self.definition)
        changed["requirements"][0]["version"] = "2"
        self.associate(self.execute(), changed)
        delta = self.reconcile()["handoff_reconciliation"]
        self.assertEqual(delta["resolved_since_handoff"], [])
        self.assertEqual(delta["unmatched"][0]["current_version"], "2")
        changed["requirements"] = []
        changed["associations"] = []
        self.call("record", "requirements", {"binding": self.binding, "request_id": "remove", "expected_revision": 3,
                                              "definition": changed})
        self.assertIsNone(self.reconcile()["handoff_reconciliation"]["unmatched"][0]["current_version"])

    def test_changed_dependency_only_invalidates_its_clause(self):
        self.handoff()
        definition = self.associate(self.execute())
        self.put("OTHER.md", "Other requirement\n")
        definition["requirements"].append({**definition["requirements"][0], "id": "R2", "source": self.ref("OTHER.md")})
        definition["associations"].append({**definition["associations"][0], "requirement_id": "R2"})
        self.call("record", "requirements", {"binding": self.binding, "request_id": "other", "expected_revision": 3,
                                              "definition": definition})
        self.put("OTHER.md", "Changed while other task is in progress\n")
        current = self.reconcile()
        self.assertEqual(current["handoff_reconciliation"]["resolved_since_handoff"], ["R1"])
        self.assertEqual(current["remaining"], ["R2"])
        self.assertEqual(current["handoff_reconciliation"]["new_remaining"], ["R2"])

    def test_wrong_missing_or_corrupt_handoff_and_caller_override_do_not_complete(self):
        self.handoff()
        for extra in ({"handoff_request_id": "missing"}, {"handoff_request_id": "init"},
                      {"binding": {**self.binding, "task_id": "next"}}, {"definition": self.definition}):
            with self.assertRaises(ValueError):
                self.reconcile(**extra)
        row = next(p for p in (self.root / ".ai-workspace/engineering/v1").rglob("*.json")
                   if json.loads(p.read_text(encoding="utf-8"))["operation"] == "prepare-handoff")
        payload = json.loads(row.read_text(encoding="utf-8"))
        payload["payload"]["remaining"] = []
        row.write_text(json.dumps(payload), encoding="utf-8")
        with self.assertRaises(ValueError):
            self.reconcile()


class ReviewRegressions(Fixture):
    def test_legacy_handoff_without_clause_provenance_stays_unknown(self):
        import task_closeout
        view = requirements.project(self.root, self.definition, budget())
        old = task_closeout.prepare_handoff(view, {"task_id": "next", "slug": "next", "output": "next.report.md",
            "request_id": "next-init"}, budget_refs=[], unknown_effects=[])
        old.pop("definition_receipt_sha256", None)
        old.pop("remaining_clause_sha256", None)
        requirements.record(self.root, self.binding, "prepare-handoff", "handoff", 1, old, budget())
        self.associate(self.execute())
        result = self.reconcile()
        self.assertEqual(result["current_definition_status"], "complete")
        self.assertEqual(result["status"], "unverified")
        self.assertEqual(result["handoff_reconciliation"]["resolved_since_handoff"], [])
        self.assertEqual(result["handoff_reconciliation"]["unmatched"][0]["reason"], "handoff_definition_unrecorded")

    def test_inline_failure_handoff_cannot_be_resolved_by_earlier_persisted_success(self):
        self.put("test_value.py", "import os, unittest\nfrom value import VALUE\n"
                 "class Value(unittest.TestCase):\n def test_value(self):\n"
                 "  self.assertEqual(VALUE, int(os.environ.get('SULDE_INTERACTIVE_EXPECTED', '2')))\n")
        definition = self.associate(self.execute())
        with mock.patch.dict(os.environ, {"SULDE_INTERACTIVE_EXPECTED": "3"}):
            failed = self.execute()
        self.assertEqual(failed["status"], "not_passed")
        definition["associations"].append({**failed["evidence"], "requirement_id": "R1", "requirement_version": "1",
            "case_id": "test_value.Value.test_value", "assertion": {"method": "assertEqual", "expected_sha256": digest(3)}})
        prepared = self.call("record", "prepare-handoff", {"binding": self.binding, "request_id": "handoff",
            "expected_revision": 2, "definition": definition, "successor": {"task_id": "next", "slug": "next",
                "output": "next.report.md", "request_id": "next-init"}})["payload"]
        self.assertEqual(prepared["payload"]["remaining"], ["R1"])
        current = self.reconcile()
        self.assertEqual(current["handoff_reconciliation"]["resolved_since_handoff"], [])
        self.assertEqual(current["status"], "unverified")
        # A later CAS receipt repeating the older green associations is not a
        # provenance repair for an inline-only handoff either.
        self.associate(self.execute())
        self.assertEqual(self.reconcile()["status"], "unverified")

    def test_reintroduced_id_and_version_cannot_complete_original_clause(self):
        self.handoff()
        removed = {**self.definition, "requirements": [], "associations": []}
        self.call("record", "requirements", {"binding": self.binding, "request_id": "remove", "expected_revision": 2,
                                              "definition": removed})
        self.put("SPEC.md", "Value equals three.\n")
        self.put("value.py", "VALUE = 3\n")
        self.put("test_value.py", "import unittest\nfrom value import VALUE\n"
                 "class Value(unittest.TestCase):\n def test_value(self): self.assertEqual(VALUE, 3)\n")
        observed = self.execute()
        replacement = copy.deepcopy(self.definition)
        replacement["requirements"][0].update(description="Value equals three", source=self.ref("SPEC.md"))
        replacement["associations"] = [{**observed["evidence"], "requirement_id": "R1", "requirement_version": "1",
            "case_id": "test_value.Value.test_value", "assertion": {"method": "assertEqual", "expected_sha256": digest(3)}}]
        self.call("record", "requirements", {"binding": self.binding, "request_id": "replacement", "expected_revision": 3,
                                              "definition": replacement})
        self.assertEqual(self.call("query", "closeout", {"binding": self.binding})["payload"]["status"], "complete")
        current = self.reconcile()
        self.assertEqual(current["handoff_reconciliation"]["resolved_since_handoff"], [])
        self.assertTrue(current["handoff_reconciliation"]["unmatched"])
        self.assertEqual(current["status"], "unverified")

    def test_git_seed_show_only_discovers_identity_explicit_binding_spawns_nothing(self):
        subprocess.run(["git", "init", "-q", str(self.root)], check=True, capture_output=True)
        first = self.call("record", "requirements", {"local_task": self.seed, "request_id": "init",
            "expected_revision": 0, "definition": {k: v for k, v in self.definition.items() if k != "binding"}})
        self.binding = first["binding"]
        result = self.execute()
        before = self.files()
        with mock.patch("subprocess.Popen", wraps=subprocess.Popen) as spawned:
            shown = reports.project(self.root, result["receipt"], task_input="context.json")
        self.assertEqual(shown["execution_count_increment"], 0)
        self.assertGreater(len(spawned.call_args_list), 0)
        for call in spawned.call_args_list:
            argv = call.args[0]
            self.assertEqual(argv[0], "git")
            self.assertIn("rev-parse", argv)
        self.assertEqual(before, self.files())
        self.put("context.json", json.dumps({"binding": self.binding, "request_id": "init"}))
        with mock.patch("subprocess.Popen", side_effect=AssertionError("explicit show spawned")):
            self.assertEqual(reports.project(self.root, result["receipt"], task_input="context.json")["status"], "ready")


class EntryTests(Fixture):
    def cli(self, *args):
        done = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/kb/report_evidence.py"),
            "--root", str(self.root), "--task-input", "context.json", *args], capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=10,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "SULDE_MANAGED_RUN_ID": "irrelevant-other-session"})
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        return json.loads(done.stdout)

    def test_actual_cli_and_mcp_local_chain(self):
        self.handoff()
        result = self.cli("run", "--adapter", "unittest", "--input", "SPEC.md", "--input", "value.py",
                          "--input", "test_value.py", "--", sys.executable, "-m", "unittest", "test_value")
        before = self.files()
        self.assertEqual(self.cli("show", result["receipt"])["execution_count_increment"], 0)
        self.assertEqual(before, self.files())
        self.associate(result)
        params = {"binding": self.binding, "handoff_request_id": "handoff"}
        expected = self.reconcile()
        before = self.files()
        messages = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "engineering_query",
                "arguments": {"operation": "closeout", "root": str(self.root), "parameters": params}}}]
        done = subprocess.run([sys.executable, "-S", "-B", str(ROOT / "tools/kb-mcp/server.py")],
            input="".join(json.dumps(row) + "\n" for row in messages), capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=10, env={**os.environ,
                "PYTHONDONTWRITEBYTECODE": "1", "SULDE_HOME": str(self.root / "absent-home"),
                "SULDE_KB_HOME": str(self.root / "absent-kb"), "SULDE_ENGINEERING_ROOTS": json.dumps([str(self.root)]),
                "SULDE_MCP_OBSERVE_INITIALIZE": "0"})
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        response = json.loads(done.stdout.splitlines()[-1])
        self.assertEqual(json.loads(response["result"]["content"][0]["text"])["payload"], expected)
        self.assertEqual(before, self.files())


if __name__ == "__main__":
    unittest.main()
