"""CLI/MCP consume real diagnosis and planner; no model or production effects."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class OutcomeReviewEntryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="outcome-review-entry-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.source = self.root / "client.py"
        self.source.write_text("import os\ndef select_target(configured):\n"
                               "    return os.environ.get('PRIVATE_FIXTURE_LITERAL', configured)\n", encoding="utf-8")
        (self.root / "consumer.py").write_text(
            "from client import select_target\ndef consume(configured):\n"
            "    return select_target(configured)\n", encoding="utf-8")
        self.parameters = {"paths": ["client.py"], "consumers": {
            "client.py": ["test_config"], "consumer.py": ["test_config"]}, "review_checks": True}

    def snapshot(self):
        return {p.relative_to(self.root).as_posix(): p.read_bytes()
                for p in self.root.rglob("*") if p.is_file()}

    def cli(self, operation, parameters):
        done = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/kb/engineering_entry.py"),
            "query", operation, "--root", str(self.root), "--input-json", json.dumps(parameters)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return json.loads(done.stdout)

    def mcp(self, operation, parameters):
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "outcome-test", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "engineering_query",
                "arguments": {"operation": operation, "root": str(self.root), "parameters": parameters}}},
        ]
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": "",
               "SULDE_HOME": str(self.root / "absent-home"), "SULDE_KB_HOME": str(self.root / "absent-kb"),
               "SULDE_ENGINEERING_ROOTS": json.dumps([str(self.root)]), "SULDE_MCP_OBSERVE_INITIALIZE": "0"}
        done = subprocess.run([sys.executable, "-S", "-B", str(ROOT / "tools/kb-mcp/server.py")],
            input="".join(json.dumps(r) + "\n" for r in requests), env=env,
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        response = next(json.loads(line) for line in done.stdout.splitlines() if json.loads(line).get("id") == 2)
        self.assertFalse(response["result"].get("isError", False), response)
        return json.loads(response["result"]["content"][0]["text"])

    def test_real_cli_diagnosis_plan_and_mcp_consume_same_current_sources(self):
        before = self.snapshot()
        diagnosis = self.cli("diagnosis", {"paths": ["client.py"]})
        plan = self.cli("verification-plan", self.parameters)
        mcp = self.mcp("verification-plan", self.parameters)
        checks = diagnosis["payload"]["review_checks"]
        self.assertTrue(checks["items"])
        self.assertTrue(any(item["kind"] == "effective_input" for item in checks["items"]))
        self.assertEqual(plan["payload"]["review_checks"], checks)
        self.assertEqual(mcp["payload"]["review_checks"], checks)
        self.assertEqual(mcp["producer"], plan["producer"])
        self.assertEqual(plan["payload"]["review_status"]["status"], "needs_source_review")
        self.assertTrue(plan["payload"]["review_gaps"])
        for gap in plan["payload"]["review_gaps"]:
            self.assertEqual(gap["targets"], ["test_config"])
            self.assertEqual(gap["target_basis"], "declared-not-proven")
            self.assertFalse(gap["needs_mapping"])
        self.assertFalse(plan["payload"]["execution_started"])
        self.assertFalse(plan["payload"]["business_authority"])
        self.assertNotIn("PRIVATE_FIXTURE_LITERAL", json.dumps(plan))
        self.assertEqual(self.snapshot(), before)

    def test_missing_mapping_stays_visible_and_source_change_renews_checks(self):
        params = {**self.parameters, "consumers": {}}
        initial = self.cli("verification-plan", params)["payload"]
        self.assertTrue(all(gap["needs_mapping"] for gap in initial["review_gaps"]))
        self.assertTrue(all(gap["unmapped_sources"] for gap in initial["review_gaps"]))
        old = {item["id"] for item in initial["review_checks"]["items"]}
        self.source.write_text("import os\ndef select_target(configured):\n"
                               "    return configured\n", encoding="utf-8")
        current = self.cli("verification-plan", self.parameters)["payload"]
        self.assertTrue(current["review_checks"]["items"])
        self.assertTrue(old.isdisjoint({item["id"] for item in current["review_checks"]["items"]}))
        expected = hashlib.sha256(self.source.read_bytes()).hexdigest()
        for item in current["review_checks"]["items"]:
            for source in item["sources"]:
                if source["path"] == "client.py":
                    self.assertEqual(source["sha256"], expected)
        self.assertEqual(current["review_status"]["status"], "needs_source_review")

    def test_unrequested_plan_and_capability_declaration_do_not_claim_adoption(self):
        done = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/kb/engineering_entry.py"),
            "query", "describe"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        capabilities = json.loads(done.stdout)["payload"]
        self.assertEqual(capabilities["capabilities"]["review_checks"]["evidence_level"], "declared")
        self.assertFalse(capabilities["agent_behavior_verified"])
        ordinary = self.cli("verification-plan", {"paths": ["client.py"]})["payload"]
        self.assertNotIn("review_checks", ordinary)
        self.assertNotIn("diagnosis", ordinary["assembly"])
        self.assertFalse(ordinary["execution_started"])


if __name__ == "__main__":
    unittest.main()
