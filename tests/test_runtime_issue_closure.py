"""Actual installer outcome -> durable issue -> entry readback, without production."""
from __future__ import annotations

from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/kb"))
sys.path.insert(0, str(ROOT / "scripts/release"))
import task_issues
from requirement_evidence import workspace_key
from codex_plugin_config import ConfigurationError
from install_issue import configuration_failure, observe
from tests import test_codex_config_preservation as install_fixtures


class RuntimeIssueInstallChainTests(unittest.TestCase):
    def setUp(self):
        self.fixture = install_fixtures.ConfigurationInstallTests(methodName="runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.target = task_issues.make_target(adapter="codex", workspace_key=workspace_key(ROOT),
                                              session_id="installer-caller")

    def test_normal_install_preserves_settings_without_inventing_issue(self):
        before = self.fixture.settings()
        result = self.fixture.run_installer(extra_environment={"CODEX_THREAD_ID": "installer-caller"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(before, self.fixture.settings())
        self.assertEqual(json.loads(result.stdout)["configuration_continuity"]["status"], "preserved")
        view = task_issues.query_issues(self.fixture.kb_home, target=self.target)
        self.assertEqual(view["issues"], [])
        self.assertFalse(view["accepted"])

    def test_exit_zero_policy_loss_is_recorded_and_visible_to_exact_caller(self):
        result = self.fixture.run_installer(extra_environment={"CODEX_THREAD_ID": "installer-caller",
                                                                "FAKE_DROP_PLUGIN_POLICY": "1"})
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertIn("plugin_configuration_continuity_changed", result.stderr)
        view = task_issues.query_issues(self.fixture.kb_home, target=self.target)
        self.assertEqual(view["unresolved"], 1, view)
        issue = view["issues"][0]
        self.assertEqual(issue["kind"], "outcome_violation")
        self.assertEqual(issue["invariant"], "plugin_user_configuration_preserved")
        self.assertEqual(issue["delivery"]["state"], "accepted")
        self.assertEqual(issue["delivery"]["transport_scope"], "process_stderr")
        self.assertIsNone(issue["disposition"])
        self.assertFalse(issue["independently_verified"])
        self.assertIn(issue["id"], result.stderr)
        other = task_issues.make_target(adapter="codex", workspace_key=workspace_key(ROOT),
                                       session_id="unrelated-caller")
        self.assertEqual(task_issues.query_issues(self.fixture.kb_home, target=other)["issues"], [])
        # A new process reads the original facts through the actual public entry.
        check = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/kb/engineering_entry.py"),
            "query", "closeout", "--root", str(ROOT), "--input-json", json.dumps({"issues": {"target": self.target}})],
            env={**os.environ, "SULDE_KB_HOME": str(self.fixture.kb_home)},
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5)
        self.assertEqual(check.returncode, 0, check.stderr + check.stdout)
        outcome = json.loads(check.stdout)["payload"]
        self.assertEqual(outcome["status"], "incomplete")
        self.assertEqual(outcome["task_completion"], "not_inferred")
        self.assertFalse(outcome["business_authority"])
        self.assertFalse(outcome["accepted"])

        # A later recovery cannot erase or multiply the same configuration
        # occurrence, nor turn generation recovery into a configuration proof.
        recovered = self.fixture.run_installer(recover_only=True,
            extra_environment={"CODEX_THREAD_ID": "installer-caller"})
        self.assertNotEqual(recovered.returncode, 0)
        after = task_issues.query_issues(self.fixture.kb_home, target=self.target)
        self.assertEqual(after["unresolved"], 1, after)
        self.assertEqual(after["issues"][0]["id"], issue["id"])
        self.assertIsNone(after["issues"][0]["disposition"])

    def test_external_caller_receives_issue_without_binding_installer_checkout(self):
        caller = self.fixture.root.resolve() / "caller-project"
        caller.mkdir()
        run = subprocess.run

        def from_caller(command, *args, **kwargs):
            if str(ROOT / "scripts/release/install_codex_plugin.py") in command:
                kwargs["cwd"] = caller
            return run(command, *args, **kwargs)

        # Only the launch cwd changes: the actual installer and issue entry run.
        with mock.patch("subprocess.run", side_effect=from_caller):
            result = self.fixture.run_installer(extra_environment={
                "CODEX_THREAD_ID": "installer-caller", "FAKE_DROP_PLUGIN_POLICY": "1"})
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertIn("plugin_configuration_continuity_changed", result.stderr)
        target = task_issues.make_target(adapter="codex", workspace_key=workspace_key(caller),
                                        session_id="installer-caller")
        view = task_issues.query_issues(self.fixture.kb_home, target=target)
        self.assertEqual(view["unresolved"], 1, view)
        self.assertEqual(task_issues.query_issues(self.fixture.kb_home, target=self.target)["issues"], [])


class InstallerIssueObservationFaultTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.home = self.root / "kb"
        self.target = task_issues.make_target(adapter="codex", workspace_key=workspace_key(self.root),
                                              session_id="installer-caller")
        self.env = mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "installer-caller"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.error = ConfigurationError("plugin_configuration_continuity_changed",
                                        expected="a" * 64, observed="b" * 64)

    def test_failed_storage_does_not_replace_original_install_error(self):
        path = self.home / "life/problems/ledger.sqlite3"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"corrupt database")
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            result = configuration_failure(self.error, kb_home=self.home, workspace=self.root,
                                           transaction_id="transaction-one")
        self.assertIsNone(result)
        self.assertIn("record_unconfirmed", stderr.getvalue())
        self.assertEqual(self.error.reason_code, "plugin_configuration_continuity_changed")
        self.assertEqual(path.read_bytes(), b"corrupt database")

    def test_broken_stderr_retains_issue_without_false_delivery(self):
        class BrokenOutput:
            def write(self, value):
                raise BrokenPipeError("injected transport closure")
            def flush(self):
                raise BrokenPipeError("injected transport closure")
        with mock.patch("sys.stderr", BrokenOutput()):
            receipt = configuration_failure(self.error, kb_home=self.home, workspace=self.root,
                                            transaction_id="transaction-two")
        self.assertTrue(receipt["persisted"])
        view = task_issues.query_issues(self.home, target=self.target)
        self.assertEqual(view["unresolved"], 1)
        self.assertEqual(view["issues"][0]["delivery"]["state"], "unknown")
        self.assertIsNone(view["issues"][0]["disposition"])

    def test_unreadable_configuration_is_not_reported_as_proven_loss(self):
        error = ConfigurationError("plugin_configuration_native_read_unavailable")
        with redirect_stderr(io.StringIO()):
            receipt = configuration_failure(error, kb_home=self.home, workspace=self.root,
                                            transaction_id="read-unavailable")
        self.assertEqual(receipt["issue"]["kind"], "observation_failure")
        self.assertEqual(receipt["issue"]["evidence"], [])
        self.assertFalse(receipt["issue"]["independently_verified"])

    def test_missing_caller_directory_does_not_invent_recipient_or_replace_error(self):
        stderr = io.StringIO()
        with mock.patch("install_issue.Path.cwd", side_effect=FileNotFoundError("caller removed")), redirect_stderr(stderr):
            result = observe(self.error, kb_home=self.home)
        self.assertIsNone(result)
        self.assertIn("observation_unavailable", stderr.getvalue())
        self.assertFalse((self.home / "life/problems/ledger.sqlite3").exists())
        self.assertEqual(self.error.reason_code, "plugin_configuration_continuity_changed")


class PackagedIssueChainTests(unittest.TestCase):
    def test_both_runtime_packages_record_current_failure_and_read_its_closeout(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            for host in ("claude", "codex"):
                with self.subTest(host=host):
                    artifact = base / host
                    stage = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/release/stage_plugin.py"),
                        "--target", host, "--output", str(artifact)], capture_output=True, text=True,
                        encoding="utf-8", errors="replace", timeout=30)
                    self.assertEqual(stage.returncode, 0, stage.stderr)
                    runtime = artifact if host == "claude" else artifact / "plugins/sulde/runtime"
                    for relative in ("scripts/kb/task_issues.py", "scripts/kb/task_issue_delivery.py",
                                     "spec/runtime-issues.md"):
                        self.assertEqual((runtime / relative).read_bytes(), (ROOT / relative).read_bytes())
                    project, home = base / (host + "-project"), base / (host + "-home")
                    project.mkdir()
                    env = {**os.environ, "PYTHONPATH": "", "SULDE_KB_HOME": str(home),
                           "SULDE_HOME": str(base / "neutral-home"), "PYTHONDONTWRITEBYTECODE": "1"}
                    payload = {"client": host, "session_id": "package-caller", "cwd": str(project),
                        "call_id": "failure-one", "tool_name": "fixture", "tool_response": {"exit_code": 7}}
                    hook = subprocess.run([sys.executable, "-B", str(runtime / "hooks/post_tool_use.py")],
                        input=json.dumps(payload), env=env, cwd=project, capture_output=True, text=True,
                        encoding="utf-8", errors="replace", timeout=10)
                    self.assertEqual(hook.returncode, 0, hook.stderr)
                    self.assertNotIn("permissionDecision", hook.stdout)
                    self.assertIn("Sulde 问题提示", hook.stdout)
                    target = task_issues.make_target(adapter=host, workspace_key=workspace_key(project),
                                                    session_id="package-caller")
                    query = subprocess.run([sys.executable, "-B", str(runtime / "scripts/kb/engineering_entry.py"),
                        "query", "closeout", "--root", str(project), "--input-json", json.dumps({"issues": {"target": target}})],
                        env=env, cwd=project, capture_output=True, text=True,
                        encoding="utf-8", errors="replace", timeout=5)
                    self.assertEqual(query.returncode, 0, query.stderr)
                    outcome = json.loads(query.stdout)["payload"]
                    self.assertEqual(outcome["status"], "incomplete")
                    self.assertEqual(outcome["issues"]["unresolved"], 1)
                    self.assertFalse(outcome["accepted"])
                    self.assertEqual(list(artifact.rglob("*.pyc")), [])


if __name__ == "__main__":
    unittest.main()
