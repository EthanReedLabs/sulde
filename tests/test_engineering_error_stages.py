"""Errors locate the failed boundary without inferring its cause or authority."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(os.environ.get("SULDE_ERROR_TEST_ROOT") or Path(__file__).resolve().parents[1])
sys.path.insert(0, str(ROOT / "scripts/kb"))
from engineering_entry import safe_evaluate


class EngineeringErrorStageTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="engineering-stage-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        (self.root / "client.py").write_text("def request():\n    return 3\n", encoding="utf-8")

    def test_valid_diagnosis_control_still_consumes_source(self):
        result = safe_evaluate("query", "diagnosis", {"paths": ["client.py"]}, root=self.root)
        self.assertEqual(result["payload"]["status"], "located")
        self.assertEqual(result["payload"]["sources"]["client.py"]["availability"], "available")
        self.assertFalse(result["payload"]["business_authority"])

    def test_missing_root_has_exact_precondition_not_a_generic_valueerror(self):
        result = safe_evaluate("query", "diagnosis", {"paths": ["client.py"]})
        self.assertEqual(result["reason"], "ValueError")
        self.assertEqual(result.get("request_reason"), "project_root_required")
        self.assertEqual(result.get("request_stage"), "project_identity")
        self.assertIn("authorized-root", result.get("recovery", ""))
        self.assertFalse(result["business_authority"])

    def test_invalid_object_is_distinct_from_a_diagnosis_failure(self):
        result = safe_evaluate("query", "diagnosis", ["private-input"], root=self.root)
        self.assertEqual(result.get("request_reason"), "parameters_object_required")
        self.assertEqual(result.get("request_stage"), "request")
        self.assertNotIn("private-input", json.dumps(result))

    def test_operation_error_discloses_stage_without_guessing_budget(self):
        result = safe_evaluate("query", "diagnosis", {"paths": "private-path"}, root=self.root)
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["reason"], "ValueError")
        self.assertEqual(result.get("error_stage"), "diagnosis")
        self.assertNotIn("observation_reason", result)
        self.assertNotIn("private-path", json.dumps(result))
        self.assertTrue(result["recovery"])

    def test_keyword_record_failure_preserves_unknown_persistence(self):
        result = safe_evaluate(action="record", operation="requirements", parameters=[])
        self.assertEqual(result["persisted"], "unknown")
        self.assertEqual(result["recovery"], "query-receipt-before-retry")
        issue = safe_evaluate(action="record", operation="issue", parameters=[])
        self.assertEqual(issue["recovery"], "query-issues-before-retry")

    def test_actual_cli_error_then_valid_query_has_no_persisted_task(self):
        environment = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
        entry = [sys.executable, "-B", str(ROOT / "scripts/kb/engineering_entry.py"),
                 "query", "diagnosis", "--root", str(self.root), "--input-json"]
        failed = subprocess.run([*entry, '{"paths":"private-path"}'],
                                env=environment, capture_output=True, text=True, timeout=10, encoding="utf-8", errors="replace")
        self.assertEqual(failed.returncode, 2, failed.stderr)
        self.assertEqual(json.loads(failed.stdout).get("error_stage"), "diagnosis")
        valid = subprocess.run([*entry, '{"paths":["client.py"]}'],
                               env=environment, capture_output=True, text=True, timeout=10, encoding="utf-8", errors="replace")
        self.assertEqual(valid.returncode, 0, valid.stderr)
        self.assertEqual(json.loads(valid.stdout)["payload"]["status"], "located")
        self.assertEqual([p.name for p in self.root.iterdir()], ["client.py"])


if __name__ == "__main__":
    unittest.main()
