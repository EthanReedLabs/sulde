"""Exact reuse decisions at persisted-record and subprocess boundaries."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests.test_test_evidence import load_module


class ReuseDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.module = load_module()
        self.now = datetime(2026, 11, 11, tzinfo=timezone.utc)
        self.identity = {"workspace_sha256": "a" * 64, "tests": ["tests.test_one"],
            "risk": "small", "runner_sha256": "b" * 64, "repository": "/one",
            "python": "/python", "python_invocation": "/venv/python", "python_prefix": "/venv",
            "python_version": "3.12", "python_dependencies": [["PyYAML", "6.0"]],
            "platform": "one", "environment_sha256": "c" * 64}
        self.key = self.module._digest(self.identity)

    def record(self, name="passed", **changes):
        log = self.root / (name + ".log")
        log.write_text("normal result\n", encoding="utf-8")
        row = {"schema": self.module.SCHEMA, "run_id": name, "evidence_key": self.key,
            **self.identity, "input_identity_before": self.identity, "input_identity_after": self.identity,
            "status": "passed", "partial": False, "exit_code": 0,
            "result": {"complete": True, "verdict": "passed", "exit_code": 0},
            "started_at": (self.now - timedelta(seconds=2)).isoformat(),
            "ended_at": (self.now - timedelta(seconds=1)).isoformat(),
            "expires_at": (self.now + timedelta(days=29)).isoformat(),
            "log": log.name, "log_sha256": hashlib.sha256(log.read_bytes()).hexdigest(), **changes}
        (self.root / (name + ".json")).write_text(json.dumps(row), encoding="utf-8")
        return row

    def check(self, identity=None):
        identity = self.identity if identity is None else identity
        return self.module.reuse_check(self.root, self.module._digest(identity),
                                      identity=identity, current=self.now)

    def test_normal_exact_hit_and_redacted_identity_misses(self):
        self.record()
        row, detail = self.check()
        self.assertEqual(row["run_id"], "passed")
        self.assertEqual(detail["reason"], "exact_unexpired_pass")
        for name, category in (("workspace_sha256", "workspace"), ("tests", "tests"),
                ("runner_sha256", "runner"), ("python_invocation", "python"),
                ("python_dependencies", "dependencies"), ("platform", "platform"),
                ("environment_sha256", "environment"), ("repository", "repository")):
            with self.subTest(name=name):
                identity = {**self.identity, name: "private-value-must-not-appear"}
                row, detail = self.check(identity)
                self.assertIsNone(row)
                self.assertEqual(detail["reason"], "input_identity_changed")
                self.assertIn(category, detail["changed_inputs"])
                self.assertNotIn("private-value", json.dumps(detail))

    def test_newest_failure_pending_drift_and_damaged_log_veto_old_pass(self):
        self.record()
        for status, reason in (("failed", "latest_not_passed"), ("pending", "pending_same_input")):
            with self.subTest(status=status):
                self.record("latest", status=status, ended_at=self.now.isoformat())
                self.assertEqual(self.check()[1]["reason"], reason)
        self.record("latest", input_identity_after={}, ended_at=self.now.isoformat())
        self.assertEqual(self.check()[1]["reason"], "latest_input_drift")
        self.record("latest", ended_at=self.now.isoformat())
        (self.root / "latest.log").write_text("corrupted", encoding="utf-8")
        self.assertEqual(self.check()[1]["reason"], "latest_incomplete_or_damaged")
        (self.root / "latest.json").write_text("{", encoding="utf-8")
        self.assertEqual(self.check()[1]["reason"], "damaged_or_unattributed_evidence")

    def test_expiry_and_ordinary_v3_are_explicit_misses(self):
        self.record(expires_at=self.now.isoformat())
        self.assertEqual(self.check()[1]["reason"], "latest_expired")
        self.record()
        (self.root / "v3.json").write_text(json.dumps({"schema": self.module.V3_SCHEMA,
            "plan_sha256": "d" * 64, "status": "passed"}), encoding="utf-8")
        self.assertEqual(self.check()[1]["reason"], "unproven_v3_identity")

    def test_docs_are_inputs_without_a_proven_profile(self):
        (self.root / "docs").mkdir()
        doc = self.root / "docs/input.md"
        doc.write_text("contract one", encoding="utf-8")
        with mock.patch.object(self.module, "ROOT", self.root), \
                mock.patch.object(self.module, "_git", return_value="docs/input.md\0"):
            before = self.module._workspace_digest()
            doc.write_text("contract two", encoding="utf-8")
            self.assertNotEqual(before, self.module._workspace_digest())

    def test_run_counts_execution_and_reuse_once_and_never_runs_hit(self):
        plan = {"schema": "sulde-test-plan-v1", "base": "dev", "head": "abc",
                "risk": "small", "tests": ["tests.test_one"], "suite": "targeted"}
        runner = self.root / "runner.py"
        runner.write_text("pass", encoding="utf-8")
        self.identity["runner_sha256"] = hashlib.sha256(runner.read_bytes()).hexdigest()
        with mock.patch.object(self.module, "evidence_root", return_value=self.root), \
                mock.patch.object(self.module, "input_identity", return_value=self.identity), \
                mock.patch.object(self.module, "_runner_python", return_value={"verified": True}), \
                mock.patch.object(self.module.platform, "platform", return_value="fixture-platform"), \
                mock.patch.object(self.module, "RUNNER", runner), \
                mock.patch.object(self.module, "clean_source_bytecode", return_value={}), \
                mock.patch.object(self.module.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
            code, first = self.module.run_plan(plan)
            self.assertEqual((code, first["execution_summary"]["executed"]), (0, 1))
            code, second = self.module.run_plan(plan)
            self.assertEqual((code, second["execution_summary"]["executed"],
                              second["execution_summary"]["reused"]), (0, 0, 1))
            self.assertEqual(first["run_id"], second["reuse_decision"]["source_run_id"])
            self.assertEqual(run.call_count, 1)
            self.assertEqual(len(list(self.root.glob("*.json"))), 1)

    def test_runner_start_timeout_and_input_drift_are_not_reusable(self):
        plan = {"base": "dev", "head": "abc", "risk": "small", "tests": ["tests.test_one"], "suite": "targeted"}
        runner = self.root / "runner.py"
        runner.write_text("pass", encoding="utf-8")
        for error in (OSError("private detail"), subprocess.TimeoutExpired("private command", 1)):
            with self.subTest(error=type(error).__name__), \
                    mock.patch.object(self.module, "evidence_root", return_value=self.root), \
                    mock.patch.object(self.module, "input_identity", return_value=self.identity), \
                    mock.patch.object(self.module, "_runner_python", return_value={}), \
                    mock.patch.object(self.module.platform, "platform", return_value="fixture-platform"), \
                    mock.patch.object(self.module, "RUNNER", runner), \
                    mock.patch.object(self.module, "clean_source_bytecode", return_value={}), \
                    mock.patch.object(self.module.subprocess, "run", side_effect=error):
                code, row = self.module.run_plan(plan, reuse=False)
                self.assertNotEqual(code, 0)
                self.assertEqual(row["status"], "inconclusive")
                self.assertFalse(row["result"]["complete"])
                self.assertNotIn("private detail", json.dumps(row))
                self.assertNotIn("private command", json.dumps(row))
                self.assertIsNone(self.module.reusable_record(self.root, self.key, current=self.module._now()))

        with mock.patch.object(self.module, "evidence_root", return_value=self.root), \
                mock.patch.object(self.module, "input_identity", side_effect=[self.identity, {**self.identity, "workspace_sha256": "drift"}]), \
                mock.patch.object(self.module, "_runner_python", return_value={}), \
                mock.patch.object(self.module.platform, "platform", return_value="fixture-platform"), \
                mock.patch.object(self.module, "RUNNER", runner), \
                mock.patch.object(self.module, "clean_source_bytecode", return_value={}), \
                mock.patch.object(self.module.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)):
            code, row = self.module.run_plan(plan, reuse=False)
            self.assertEqual((code, row["status"], row["input_drift"]), (1, "inconclusive", True))

    def test_real_missing_dependency_preflight_never_creates_evidence_or_starts_suite(self):
        python_home = self.root / "venv"
        subprocess.run([sys.executable, "-B", "-m", "venv", "--without-pip", str(python_home)],
                       check=True, capture_output=True)
        python = python_home / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
        plan = self.root / "plan.json"
        plan.write_text(json.dumps({"base": "dev", "head": "abc", "risk": "small",
            "tests": ["tests.test_test_evidence"], "suite": "targeted"}), encoding="utf-8")
        evidence = self.root / "evidence"
        import os
        result = subprocess.run([str(python), "-B", str(Path(self.module.__file__)),
            "run", "--plan-file", str(plan)], env={**os.environ,
                "SULDE_TEST_EVIDENCE_HOME": str(evidence), "SULDE_CANDIDATE_PYTHON": str(python),
                "PYTHONDONTWRITEBYTECODE": "1"}, capture_output=True, text=True, encoding="utf-8", errors="replace")
        self.assertEqual(result.returncode, 3, result.stderr)
        row = json.loads(result.stdout)
        self.assertEqual(row["status"], "environment_failed")
        self.assertEqual(row["execution_summary"]["not_run"], 1)
        self.assertIn("No module named 'yaml'", row["message"])
        self.assertFalse(evidence.exists())


if __name__ == "__main__":
    unittest.main()
