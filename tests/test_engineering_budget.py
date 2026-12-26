"""Budget evidence survives actual error consumers; no raw exception disclosure."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/kb"))
import diagnostic_chain
from engineering_contract import DEFAULT_LIMITS, EvaluationBudget
from engineering_entry import safe_evaluate
from tests import test_engineering_entry as fixtures


class BudgetTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        (self.root / "client.py").write_text("def request(timeout=5):\n    return timeout\n", encoding="utf-8")

    def query(self, budget, **params):
        return safe_evaluate("query", "diagnosis", {"paths": ["client.py"], **params}, root=self.root, budget=budget)

    def normal(self):
        result = self.query(EvaluationBudget(time.monotonic() + 2))
        self.assertIn("payload", result, result)
        self.assertEqual(result["payload"]["status"], "located")
        self.assertNotIn("observation_reason", result)
        self.assertFalse(result["payload"]["persisted"])

    def error(self, result, reason, stage):
        self.assertEqual(result["schema"], "sulde-engineering-error-v1")
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["reason"], "ValueError")
        self.assertFalse(result["business_authority"])
        self.assertFalse(result["persisted"])
        self.assertIsNone(result["recovery"])
        self.assertEqual(result.get("observation_reason"), reason)
        self.assertEqual(result.get("observation_stage"), stage)

    def test_deadline_identity_and_fresh_query_recovery(self):
        self.normal()
        result = self.query(EvaluationBudget(0, clock=lambda: 1))
        self.error(result, "deadline_exhausted", "implementation_identity")
        self.normal()

    def test_capacity_identity(self):
        self.normal()
        limits = {**DEFAULT_LIMITS, "read_bytes": 0}
        result = self.query(EvaluationBudget(time.monotonic() + 2, limits=limits))
        self.error(result, "capacity_exhausted", "implementation_identity")

    def test_cancelled_observation_does_not_cancel_next_query(self):
        self.normal()
        budget = EvaluationBudget(time.monotonic() + 2)
        budget.cancel()
        self.error(self.query(budget), "observation_cancelled", "implementation_identity")
        self.normal()

    def test_expiry_after_real_project_read_survives_publication(self):
        self.normal()
        clock = [0]
        budget = EvaluationBudget(1, clock=lambda: clock[0])
        read = diagnostic_chain.read_bytes

        def finishes_after_deadline(*args, **kwargs):
            content = read(*args, **kwargs)
            clock[0] = 2
            return content

        with patch.object(diagnostic_chain, "read_bytes", side_effect=finishes_after_deadline):
            result = self.query(budget)
        self.error(result, "deadline_exhausted", "publication")
        self.assertNotIn("payload", result)

    def test_output_capacity_is_not_input_error(self):
        self.normal()
        limits = {**DEFAULT_LIMITS, "output_bytes": 1}
        result = self.query(EvaluationBudget(time.monotonic() + 2, limits=limits))
        self.error(result, "capacity_exhausted", "publication")

    def test_invalid_input_is_not_reclassified_from_budget_state(self):
        budget = EvaluationBudget(time.monotonic() + 2)
        budget.cancel()
        # Input validation fails before the cancelled observation is evaluated.
        result = safe_evaluate("query", "diagnosis", ["private-token"], root=self.root, budget=budget)
        self.assertEqual(result["reason"], "ValueError")
        self.assertNotIn("observation_reason", result)
        self.assertNotIn("private-token", json.dumps(result))

    def test_private_invalid_path_is_not_disclosed_or_called_a_budget_failure(self):
        result = self.query(EvaluationBudget(time.monotonic() + 2), paths=["/private/secret/token"])
        self.assertEqual(result["status"], "unavailable")
        self.assertNotIn("observation_reason", result)
        self.assertNotIn("secret", json.dumps(result))

    def test_record_failure_keeps_unknown_effect_and_readback_instruction(self):
        result = safe_evaluate("record", "requirements", {}, root=self.root,
                               budget=EvaluationBudget(0, clock=lambda: 1))
        self.assertEqual(result["persisted"], "unknown")
        self.assertEqual(result["recovery"], "query-receipt-before-retry")
        self.assertEqual(result.get("observation_reason"), "deadline_exhausted")
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["client.py"])


class BudgetEntryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.EntryTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.spec = self.fixture.root / "runtime/spec/task-context.md"
        self.original = self.spec.read_bytes()

    def assert_capacity(self, value):
        self.assertEqual(value["status"], "unavailable")
        self.assertEqual(value["reason"], "ValueError")
        self.assertEqual(value.get("observation_reason"), "capacity_exhausted")
        self.assertEqual(value.get("observation_stage"), "implementation_identity")
        self.assertFalse(value["persisted"])
        self.assertFalse(value["business_authority"])

    def test_actual_cli_normal_external_size_fault_and_recovery(self):
        before = self.fixture.run_cli("query", "describe")
        self.assertEqual(before.returncode, 0, before.stdout + before.stderr)
        self.spec.write_bytes(b"x" * (8 * 1024 * 1024))
        snapshot = self.fixture.snapshot()
        try:
            failure = self.fixture.run_cli("query", "describe")
            self.assertEqual(failure.returncode, 2, failure.stdout + failure.stderr)
            self.assert_capacity(json.loads(failure.stdout))
            self.assertEqual(self.fixture.snapshot(), snapshot)
        finally:
            self.spec.write_bytes(self.original)
        after = self.fixture.run_cli("query", "describe")
        self.assertEqual(after.returncode, 0, after.stdout + after.stderr)
        self.assertEqual(json.loads(before.stdout), json.loads(after.stdout))

    def test_actual_mcp_tool_error_ping_and_new_process_recovery(self):
        for relative in ("tools/kb-mcp/server.py", "tools/kb-index/ingest_contract.py", "scripts/kb/sulde_paths.py"):
            target = self.fixture.root / "runtime" / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / relative, target)
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                "name": "engineering_query", "arguments": {"operation": "describe"}}},
            {"jsonrpc": "2.0", "id": 3, "method": "ping"},
        ]

        def call():
            run = subprocess.run([sys.executable, "-B", "-S", str(self.fixture.root / "runtime/tools/kb-mcp/server.py")],
                input="".join(json.dumps(row) + "\n" for row in requests),
                env={**self.fixture.environment, "SULDE_MCP_OBSERVE_INITIALIZE": "0"},
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            replies = [json.loads(line) for line in run.stdout.splitlines()]
            self.assertEqual(replies[2], {"jsonrpc": "2.0", "id": 3, "result": {}})
            self.assertIn("result", replies[1], run.stdout + run.stderr)
            return replies[1]["result"]

        normal = call()
        self.assertFalse(normal["isError"])
        self.spec.write_bytes(b"x" * (8 * 1024 * 1024))
        snapshot = self.fixture.snapshot()
        try:
            failure = call()
            self.assertTrue(failure["isError"])
            self.assert_capacity(json.loads(failure["content"][0]["text"]))
            self.assertEqual(self.fixture.snapshot(), snapshot)
        finally:
            self.spec.write_bytes(self.original)
        recovered = call()
        self.assertFalse(recovered["isError"])
        self.assertEqual(normal, recovered)


if __name__ == "__main__":
    unittest.main()
