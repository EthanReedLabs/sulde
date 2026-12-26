"""Real producer -> reader -> closeout, paired with invalid boundary inputs."""
from __future__ import annotations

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
from engineering_contract import EvaluationBudget, digest, task_binding
import requirement_evidence as evidence
import task_closeout as closeout
import verification_plan as verification


def budget():
    return EvaluationBudget(time.monotonic() + 5)


class Project(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.put("SPEC.md", "VALUE is two")
        self.put("value.py", "VALUE = 2\n")
        self.put("test_value.py", "import unittest\nfrom value import VALUE\nclass Value(unittest.TestCase):\n def test_value(self): self.assertEqual(VALUE, 2)\n")
        self.binding = task_binding(project_key="project", workspace_key=evidence.workspace_key(self.root), task_id="task", task_version="1", definition_sha256=digest("task"), caller_instance="test", adapter="cli")
        self.definition = {"binding": self.binding, "requirements": [{"id": "R1", "version": "1", "required": True, "scope": "unit assertion", "description": "VALUE equals two", "source": {"path": "SPEC.md", "sha256": self.sha("SPEC.md")}}], "associations": []}

    def put(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def sha(self, name):
        return hashlib.sha256((self.root / name).read_bytes()).hexdigest()

    def produce(self, adapter="unittest"):
        plan = verification.plan(["value.py"], {"value.py": ["test_value"]})
        plan.update(binding=self.binding, inputs=["value.py", "test_value.py", "SPEC.md"], argv=[sys.executable, "-m", "unittest", "test_value"] if adapter == "unittest" else [sys.executable, "-c", "pass"], cwd=".", adapter=adapter)
        rc, row = verification.run_v3(plan, root=self.root, evidence_dir=self.root / "evidence")
        path = "evidence/" + row["run_id"] + "/evidence.json"
        self.definition["associations"].append({"requirement_id": "R1", "requirement_version": "1", "path": path, "sha256": self.sha(path), "case_id": "test_value.Value.test_value", "assertion": getattr(self, "assertion", {"method": "assertEqual", "expected_sha256": digest(2)})})
        return rc, row

    def view(self):
        return evidence.project(self.root, self.definition, budget())

    def test_actual_producer_reader_closeout(self):
        rc, row = self.produce()
        self.assertEqual(rc, 0)
        self.assertEqual(row["cases"][0]["outcome"], "passed")
        self.assertTrue(row["cases"][0]["assertions"][0]["passed"])
        self.assertEqual(row["execution_environment"]["status"], "observed")
        self.assertEqual(row["execution_environment"]["python_version"], ".".join(map(str, sys.version_info[:3])))
        self.assertEqual(self.view()["requirements"][0]["observations"][0]["execution_environment"], row["execution_environment"])
        self.assertEqual(self.view()["requirements"][0]["assessment"], "supported")
        self.assertEqual(closeout.assess(self.view())["status"], "complete")
        self.assertEqual(closeout.assess(self.view(), boundary="independent-review")["status"], "candidate-awaiting-independent-review")

    def test_exit_zero_cannot_support_clause(self):
        self.assertEqual(self.produce("exit-only")[0], 0)
        self.assertEqual(self.view()["requirements"][0]["assessment"], "unverified")

    def test_oversized_environment_observation_does_not_prevent_test(self):
        # Exceed the observation budget, not Windows' per-variable 32767 limit.
        padding = {f"SULDE_TEST_PADDING_{index}": "x" * 23000 for index in range(3)}
        with mock.patch.dict(os.environ, padding):
            rc, row = self.produce()
        self.assertEqual(rc, 0)
        self.assertEqual(row["execution_environment"]["status"], "partial")
        self.assertIsNone(row["execution_environment"]["effective_environment_sha256"])

    def test_oversized_case_observation_is_paged_without_inventing_clause_support(self):
        methods = "".join(f" def test_many_{i}(self):\n  for _ in range(100): self.assertTrue(True)\n" for i in range(5))
        self.put("test_value.py", "import unittest\nclass Value(unittest.TestCase):\n" + methods)
        rc, row = self.produce()
        self.assertEqual(rc, 0)
        self.assertEqual(row["case_coverage"], "observed-cases")
        self.assertEqual(row["case_count"], 5)
        self.assertIn("cases_ref", row)
        self.assertEqual(self.view()["requirements"][0]["assessment"], "unverified")

    def test_empty_test_or_wrong_assertion_cannot_support_clause(self):
        self.put("test_value.py", "import unittest\nclass Value(unittest.TestCase):\n def test_value(self): pass\n")
        self.produce()
        self.assertEqual(self.view()["requirements"][0]["assessment"], "unverified")
        self.put("test_value.py", "import unittest\nclass Value(unittest.TestCase):\n def test_value(self): self.assertEqual(1, 1)\n")
        self.definition["associations"] = []
        self.produce()
        self.assertEqual(self.view()["requirements"][0]["assessment"], "unverified")

    def test_same_size_same_timestamp_drift_is_stale(self):
        self.produce()
        stamp = (self.root / "value.py").stat()
        self.put("value.py", "VALUE = 3\n")
        os.utime(self.root / "value.py", ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        self.assertEqual(self.view()["requirements"][0]["observations"][0]["validity"], "stale")

    def test_log_replacement_invalidates(self):
        _, row = self.produce()
        self.put(row["log"]["path"], "faked output")
        self.assertEqual(self.view()["requirements"][0]["assessment"], "unverified")

    def test_case_failure_is_refuted(self):
        self.put("value.py", "VALUE = 3\n")
        self.assertNotEqual(self.produce()[0], 0)
        self.assertEqual(self.view()["requirements"][0]["assessment"], "contradicted")

    def test_skip_is_unknown(self):
        self.put("test_value.py", "import unittest\nclass Value(unittest.TestCase):\n @unittest.skip('not supported')\n def test_value(self): pass\n")
        self.produce()
        self.assertEqual(self.view()["requirements"][0]["assessment"], "unverified")

    def test_old_schema_and_report_are_not_v3(self):
        for schema in ("sulde-test-evidence-v1", "sulde-test-evidence-v2", "report", "unknown"):
            self.put("old.json", json.dumps({"schema": schema, "status": "passed", "exit_code": 0}))
            self.definition["associations"] = [{"requirement_id": "R1", "requirement_version": "1", "path": "old.json", "sha256": self.sha("old.json"), "case_id": "case"}]
            self.assertEqual(self.view()["requirements"][0]["assessment"], "unverified")

    def test_wrong_clause_version(self):
        self.produce()
        self.definition["associations"][0]["requirement_version"] = "old"
        self.assertEqual(self.view()["requirements"][0]["observations"][0]["validity"], "stale")

    def test_readonly_query_no_task_creates_nothing(self):
        before = sorted(p.relative_to(self.root).as_posix() for p in self.root.rglob("*"))
        result = entry.evaluate("query", "requirements", root=self.root)
        self.assertEqual(result["payload"]["status"], "unknown")
        entry.evaluate("query", "receipt", {"binding": self.binding, "request_id": "lost"}, root=self.root)
        after = sorted(p.relative_to(self.root).as_posix() for p in self.root.rglob("*"))
        self.assertEqual(before, after)

    def test_receipt_replay_conflict_and_cas(self):
        first = evidence.record(self.root, self.binding, "requirements", "request", 0, self.definition, budget())
        self.assertEqual(first, evidence.record(self.root, self.binding, "requirements", "request", 0, self.definition, budget()))
        changed = copy.deepcopy(self.definition)
        changed["requirements"][0]["description"] = "other"
        with self.assertRaisesRegex(ValueError, "request identity conflict"):
            evidence.record(self.root, self.binding, "requirements", "request", 1, changed, budget())
        with self.assertRaisesRegex(ValueError, "revision conflict"):
            evidence.record(self.root, self.binding, "requirements", "second", 0, changed, budget())
        received = entry.evaluate("query", "receipt", {"binding": self.binding, "request_id": "request"}, root=self.root)
        self.assertEqual(received["payload"]["receipt"], first)

    def test_wrong_workspace_rejected(self):
        wrong = {**self.binding, "workspace_key": "other"}
        with self.assertRaises(ValueError):
            evidence.receipts(self.root, wrong, budget())

    def test_invalid_binding_kind_never_creates_receipt_directory(self):
        malformed = {**self.binding, "kind": "ephemeral"}
        with self.assertRaisesRegex(ValueError, "explicit task"):
            evidence.record(self.root, malformed, "requirements", "request", 0, self.definition, budget())
        self.assertFalse((self.root / ".ai-workspace").exists())

    def test_symlink_and_special_sources_rejected(self):
        (self.root / "alias").symlink_to(self.root / "SPEC.md")
        with self.assertRaises(OSError):
            evidence.read_bytes(self.root, "alias", budget())
        if hasattr(os, "mkfifo"):
            os.mkfifo(self.root / "fifo")
            with self.assertRaises(ValueError):
                evidence.read_bytes(self.root, "fifo", budget())
        else:
            # Native Windows device names are a special-file boundary too.
            with self.assertRaises((OSError, ValueError)):
                evidence.read_bytes(self.root, "NUL", budget())
        (self.root / "diralias").symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(OSError):
            evidence.read_bytes(self.root, "diralias/SPEC.md", budget())

    def test_empty_and_missing_do_not_complete(self):
        self.assertEqual(closeout.assess(self.view())["status"], "unverified")
        self.definition["requirements"] = []
        self.assertEqual(closeout.assess(self.view())["status"], "unverified")

    def test_handoff_independent_id_and_no_authority(self):
        target = {"task_id": "next", "slug": "next", "output": ".codex-agent/next.report.md", "request_id": "next-request"}
        handoff = closeout.prepare_handoff(self.view(), target, budget_refs=[digest("prior-cost")], unknown_effects=["unsettled"])
        receipt = evidence.record(self.root, self.binding, "prepare-handoff", "handoff", 0, handoff, budget())
        delivered = closeout.consume_handoff(receipt, task_id="next", slug="next", output=target["output"], root=self.root)
        self.assertFalse(delivered["authority_transferred"])
        self.assertEqual(delivered["remaining"], ["R1"])
        with self.assertRaisesRegex(ValueError, "budget|deadline"):
            closeout.consume_handoff(receipt, task_id="next", slug="next", output=target["output"], root=self.root,
                                     budget=EvaluationBudget(time.monotonic() - 1))
        self.put("SPEC.md", "changed requirement")
        with self.assertRaisesRegex(ValueError, "source changed"):
            closeout.consume_handoff(receipt, task_id="next", slug="next", output=target["output"], root=self.root)
        with self.assertRaises(ValueError):
            closeout.consume_handoff(receipt, task_id="task", slug="next", output=target["output"])

    def test_actual_cli_same_core(self):
        self.produce()
        params = {"binding": self.binding, "definition": self.definition}
        completed = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/kb/engineering_entry.py"), "query", "closeout", "--root", str(self.root), "--input-json", json.dumps(params)], capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        self.assertEqual(json.loads(completed.stdout)["payload"], entry.evaluate("query", "closeout", params, root=self.root)["payload"])

    def test_fresh_budget_after_long_lived_import(self):
        time.sleep(0.51)
        self.assertEqual(entry.evaluate("query", "describe")["payload"]["phase"], "evidence-closeout")

    def test_deadline_failure_does_not_publish(self):
        expired = EvaluationBudget(time.monotonic() - 1)
        with self.assertRaises(ValueError):
            evidence.record(self.root, self.binding, "requirements", "request", 0, self.definition, expired)
        self.assertFalse((self.root / ".ai-workspace").exists())

    def test_no_mapping_sidecar_does_nothing(self):
        self.assertIsNone(entry.managed_observation(self.root, None))
        self.assertEqual(entry.managed_observation(self.root, "missing.json")["status"], "degraded")

    def test_risk_selection_not_file_count(self):
        self.assertEqual(verification.plan(["value.py"], {"value.py": ["test_value"]})["risk"], "small")
        self.assertEqual(verification.plan(["spec/shared.md"], {})["risk"], "refactor")
        self.assertEqual(verification.plan(["unknown.py"], {})["risk"], "refactor")
        self.assertEqual(verification.plan(["skills/task/SKILL.md"], {})["risk"], "medium")
        self.assertIn("document-links-and-diff", verification.plan(["docs/report.md"], {})["targets"])

    def test_real_failure_conflict_and_explicit_correction_preserve_history(self):
        self.assertion = {"method": "assertNotEqual", "expected_sha256": digest("1")}
        self.put("test_value.py", "import os, unittest\nclass Value(unittest.TestCase):\n def test_value(self): self.assertNotEqual(os.environ.get('SULDE_P2_FAIL'), '1')\n")
        _, original = self.produce()
        with mock.patch.dict(os.environ, {"SULDE_P2_FAIL": "1"}):
            _, failed = self.produce()
        self.assertNotEqual(original["execution_environment"]["effective_environment_sha256"], failed["execution_environment"]["effective_environment_sha256"])
        self.assertNotIn("SULDE_P2_FAIL", json.dumps(failed["execution_environment"]))
        self.assertEqual(self.view()["requirements"][0]["assessment"], "conflicting")
        self.produce()
        self.definition["associations"][-1]["supersedes"] = [r["sha256"] for r in self.definition["associations"][:-1]]
        self.definition["associations"][-1]["supersedes_reason"] = "failure-triggering environment corrected; same clause and test"
        result = self.view()["requirements"][0]
        self.assertEqual(result["assessment"], "supported")
        self.assertEqual(len(result["observations"]), 3)

    def test_pending_or_damaged_evidence_does_not_fall_back_to_old_green(self):
        self.produce()
        self.put("pending.json", json.dumps({"schema": "sulde-test-evidence-v3", "binding": self.binding, "complete": False}))
        self.definition["associations"].append({"requirement_id": "R1", "requirement_version": "1", "path": "pending.json", "sha256": self.sha("pending.json"), "case_id": "test_value.Value.test_value"})
        self.assertEqual(self.view()["requirements"][0]["assessment"], "unverified")

    def test_actual_mcp_protocol_and_same_producer_without_kb(self):
        self.produce()
        params = {"binding": self.binding, "definition": self.definition}
        environment = {**os.environ, "SULDE_KB_HOME": str(self.root / "no-kb"), "SULDE_ENGINEERING_ROOTS": json.dumps([str(self.root)])}
        command = [sys.executable, "-S", "-B", str(ROOT / "scripts/kb/kb-mcp"), "--engineering-python", sys.executable]
        requests = [
            {"jsonrpc": "2.0", "id": 0, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "invented"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "engineering_query", "arguments": {"operation": "closeout", "root": str(self.root), "parameters": params}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "engineering_query", "arguments": {"operation": "requirements", "root": "/private"}}},
        ]
        completed = subprocess.run(command, input="bad json\n" + "".join(json.dumps(r) + "\n" for r in requests), capture_output=True, text=True, encoding="utf-8", errors="replace", env=environment, timeout=10, check=False)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        rows = [json.loads(line) for line in completed.stdout.splitlines()]
        self.assertEqual(rows[0]["error"]["code"], -32700)
        self.assertEqual(rows[1]["error"]["code"], -32002)
        self.assertEqual(rows[2]["result"]["protocolVersion"], "2024-11-05")
        self.assertIn("engineering_query", [tool["name"] for tool in rows[3]["result"]["tools"]])
        self.assertEqual(json.loads(rows[4]["result"]["content"][0]["text"])["payload"], entry.evaluate("query", "closeout", params, root=self.root)["payload"])
        self.assertTrue(rows[5]["result"]["isError"])
        self.assertFalse((self.root / "no-kb").exists())

    def test_actual_test_evidence_entry_and_retention_reader(self):
        import runpy
        selected = verification.plan(["value.py"], {"value.py": ["test_value"]})
        selected.update(binding=self.binding, inputs=["value.py", "test_value.py", "SPEC.md"], argv=[sys.executable, "-m", "unittest", "test_value"], cwd=".", adapter="unittest", project_root=str(self.root), evidence_dir=str(self.root / "evidence"))
        self.put("plan.json", json.dumps(selected))
        completed = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/kb/test-evidence.py"), "run", "--plan-file", str(self.root / "plan.json")], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10, check=False)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        row = json.loads(completed.stdout)
        runtime = runpy.run_path(str(ROOT / "scripts/kb/test-evidence.py"))
        records = runtime["_records"](self.root / "evidence", strict=True)
        self.assertEqual(len(records), 2)
        self.assertTrue(all(r["schema"] == "sulde-test-evidence-v3" for _, r in records))
        from event_observer import adapt_test_evidence, EventSource
        source = EventSource(self.root, self.root / "evidence" / row["run_id"] / "evidence.json", "test", "test_evidence", adapt_test_evidence, "json")
        normalized = adapt_test_evidence(row, source, 1)
        self.assertEqual(normalized["attributes"]["test_count"], 1)

    def test_concurrent_revision_one_winner_and_corrupt_chain_not_empty(self):
        from concurrent.futures import ThreadPoolExecutor
        import threading
        barrier = threading.Barrier(2)
        def writer(index):
            barrier.wait()
            try:
                return evidence.record(self.root, self.binding, "requirements", "r" + str(index), 0, self.definition, budget())
            except (OSError, ValueError):
                return None
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(writer, range(2)))
        self.assertEqual(sum(r is not None for r in results), 1)
        receipt = next((self.root / ".ai-workspace").rglob("*.json"))
        receipt.write_text("damaged", encoding="utf-8")
        with self.assertRaises(ValueError):
            evidence.receipts(self.root, self.binding, budget())

    def test_queries_audit_no_writes_or_command_execution(self):
        self.produce()
        params = {"binding": self.binding, "definition": self.definition}
        def audit(event, args):
            if event == "open":
                mode, flags = args[1], args[2]
                if (isinstance(mode, str) and any(c in mode for c in "wax+")) or (isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)):
                    raise AssertionError("query write")
            if event in {"os.mkdir", "os.remove", "os.rename", "subprocess.Popen"}:
                raise AssertionError("query side effect")
        # Audit hooks cannot be removed; run them only in the dedicated child.
        import inspect
        import textwrap
        script = "import sys, os, json\nfrom pathlib import Path\nsys.dont_write_bytecode=True\nsys.path.insert(0, sys.argv[1])\nimport engineering_entry as entry\n" + textwrap.dedent(inspect.getsource(audit)) + "\nsys.addaudithook(audit)\np=json.loads(sys.argv[3])\nfor op in ('requirements','closeout','receipt'):\n r=entry.evaluate('query',op,p,root=Path(sys.argv[2])); assert r['schema']=='sulde-engineering-view-v1'\n"
        child = subprocess.run([sys.executable, "-B", "-c", script, str(ROOT / "scripts/kb"), str(self.root), json.dumps(params)], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10, check=False)
        self.assertEqual(child.returncode, 0, child.stderr)

    def test_long_lived_mcp_second_request_fresh_budget(self):
        command = [sys.executable, "-S", "-B", str(ROOT / "tools/kb-mcp/server.py")]
        environment = {**os.environ, "SULDE_KB_HOME": str(self.root / "absent")}
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", env=environment) as process:
            def send(row):
                process.stdin.write(json.dumps(row) + "\n")
                process.stdin.flush()
            send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            self.assertIn("result", json.loads(process.stdout.readline()))
            send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            for request_id in (2, 3):
                time.sleep(0.51)
                send({"jsonrpc": "2.0", "id": request_id, "method": "tools/call", "params": {"name": "engineering_query", "arguments": {"operation": "describe"}}})
                self.assertFalse(json.loads(process.stdout.readline())["result"]["isError"])
            process.stdin.close()
            process.wait(timeout=5)

    def test_paired_local_performance(self):
        import statistics
        query, pure, record, noop = [], [], [], []
        for index in range(20):
            start = time.perf_counter()
            entry.managed_observation(self.root, None)
            noop.append((time.perf_counter() - start) * 1000)
            start = time.perf_counter()
            view = self.view()
            closeout.assess(view)
            pure.append((time.perf_counter() - start) * 1000)
            start = time.perf_counter()
            entry.evaluate("query", "verification-plan", {"paths": ["value.py"], "consumers": {"value.py": ["test_value"]}}, root=self.root)
            query.append((time.perf_counter() - start) * 1000)
            start = time.perf_counter()
            evidence.record(self.root, self.binding, "requirements", "bench" + str(index), index, self.definition, budget())
            record.append((time.perf_counter() - start) * 1000)
        result = {"pairs": 20, "no_mapping_p95_ms": sorted(noop)[18], "small_plan_p95_ms": sorted(query)[18], "record_p95_ms": sorted(record)[18], "record_median_ms": statistics.median(record), "projection_p95_ms": sorted(pure)[18]}
        print(json.dumps({"phase2_local_performance": result}))
        self.assertLess(result["no_mapping_p95_ms"], 5)
        self.assertLess(result["projection_p95_ms"], 10)
        self.assertLess(result["record_median_ms"], 50)
        self.assertLess(result["record_p95_ms"], 100)
        self.assertLess(result["small_plan_p95_ms"], 100)


class ManagedEntryTests(unittest.TestCase):
    def test_real_successor_input_and_complete_scope_sidecar(self):
        from tests.test_guardian_s2_runtime import IsolatedChain
        from tests.test_r3_real_entry_chain import RUNTIME
        with tempfile.TemporaryDirectory() as temporary:
            chain = IsolatedChain(Path(temporary), mode="wellbehaved")
            root = chain.worktree.resolve()
            binding = task_binding(project_key="project", workspace_key=evidence.workspace_key(root), task_id="old", task_version="1", definition_sha256=digest("old"), caller_instance="test", adapter="cli")
            source_view = {"schema": "sulde-requirement-evidence-v1", "binding": binding, "requirements": [{"id": "R", "required": True, "assessment": "unverified"}]}
            handoff = closeout.prepare_handoff(source_view, {"task_id": "embed", "slug": "embed", "output": ".codex-agent/embed.last.md", "request_id": "successor"}, budget_refs=[digest("previous-cost")], unknown_effects=[])
            receipt = evidence.record(root, binding, "prepare-handoff", "prepare", 0, handoff, budget())
            path = root / ".codex-agent/handoff.json"
            path.write_text(json.dumps(receipt), encoding="utf-8")
            command = [sys.executable, "-B", str(RUNTIME), "run", str(root), "embed", str(chain.brief), "--timeout", "15", "--task-id", "embed", "--engineering-handoff", ".codex-agent/handoff.json"]
            result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace", env=chain.environment(), timeout=30, check=False)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("Engineering handoff (data only, no authority)", chain.captured_prompt())
            self.assertIn(receipt["sha256"], chain.captured_prompt())
            launch = json.loads((chain.state / "embed.launch.json").read_text(encoding="utf-8"))
            self.assertEqual(launch["description"]["engineering_handoff_sha256"], receipt["sha256"])
            self.assertEqual(chain.probe().stdout.strip(), "ok 2")

    def test_broken_output_does_not_escape_sidecar(self):
        from tests.test_r3_real_entry_chain import load_runtime_module
        runtime = load_runtime_module()
        with mock.patch("builtins.print", side_effect=BrokenPipeError("closed")):
            runtime._display_engineering_closeout(ROOT, "absent.json", "task")

    def test_real_managed_success_and_corrupt_sidecar_duplicate(self):
        from tests.test_guardian_s2_runtime import IsolatedChain
        from tests.test_r3_real_entry_chain import RUNTIME
        with tempfile.TemporaryDirectory() as temporary:
            chain = IsolatedChain(Path(temporary), mode="wellbehaved")
            (chain.worktree / "mapping.json").write_text("corrupt", encoding="utf-8")
            command = [sys.executable, "-B", str(RUNTIME), "run", str(chain.worktree), "embed", str(chain.brief), "--timeout", "15", "--task-id", "embed", "--engineering-mapping", "mapping.json"]
            result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace", env=chain.environment(), timeout=30, check=False)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn('"status": "degraded"', result.stdout)
            prompt = chain.captured_prompt()
            self.assertIn("目标没实现时，当前断言是否仍会通过", prompt)
            for operation in ("checkpoint", "verification-plan"):
                self.assertIn("query " + operation, prompt)
            self.assertIn("record checkpoint或judgment", prompt)
            self.assertIn(str(ROOT / "scripts/kb/engineering_entry.py"), prompt)
            self.assertEqual(chain.probe().stdout.strip(), "ok 2")
            original = (chain.state / "embed.status").read_bytes()
            binding = task_binding(project_key="project", workspace_key=evidence.workspace_key(chain.worktree.resolve()),
                task_id="embed", task_version="1", definition_sha256=digest("embed"), caller_instance="test", adapter="cli")
            pending_view = {"schema": "sulde-requirement-evidence-v1", "binding": binding,
                            "requirements": [{"id": "remaining", "required": True, "assessment": "unverified"}]}
            prepared = closeout.prepare_handoff(pending_view,
                {"task_id": "next", "slug": "next", "output": ".codex-agent/next.last.md", "request_id": "next"},
                budget_refs=[], unknown_effects=[])
            evidence.record(chain.worktree.resolve(), binding, "prepare-handoff", "prepare", 0, prepared, budget())
            self.assertEqual((chain.state / "embed.status").read_bytes(), original)
            repeated = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace", env=chain.environment(), timeout=30, check=False)
            self.assertEqual(repeated.returncode, 0, repeated.stdout + repeated.stderr)
            self.assertIn("no new launch", repeated.stdout)
            self.assertEqual((chain.state / "embed.status").read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
