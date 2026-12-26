"""Input-only repair boundaries; production-shaped CLI uses a local program."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tests.test_r3_real_entry_chain import load_runtime_module

ROOT = Path(__file__).resolve().parents[1]


class CloseoutInputTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runtime = load_runtime_module()

    def prompt(self, root, **kwargs):
        return self.runtime.execution_prompt("# Task\nSave report in prose-only.md.\n", root,
            provider="codex", intent_path=root / "intent.json", intent_id="fixture", **kwargs)

    def test_absent_or_unknown_budget_does_not_invent_a_deadline(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for value in (None, 0, -1, True, float("inf"), float("nan")):
                with self.subTest(value=value):
                    prompt = self.prompt(root, timeout_seconds=value)
                    self.assertNotIn("本次执行上限：", prompt)
                    self.assertNotIn("已绑定的任务报告目标", prompt)
            self.assertEqual(list(root.iterdir()), [])

    def test_actual_fractional_budget_and_validated_target_are_data_only(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            report = "guardian-program/reports/本次结果.md"
            validated = self.runtime._durable_worker_report_relative_path(["value.py", report])
            prompt = self.prompt(root, timeout_seconds=15.5, durable_report_relative=validated)
            self.assertIn("本次执行上限：15.5 秒", prompt)
            self.assertIn('已绑定的任务报告目标（工作区相对路径）："' + report + '"', prompt)
            self.assertNotIn('相对路径）："prose-only.md"', prompt)
            self.assertIn("不填虚构通过证据", prompt)
            self.assertEqual(list(root.iterdir()), [])

    def test_no_provider_brand_selects_another_execution_method(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for provider in ("codex", "claude", "adapter:cli-jsonl-v1"):
                prompt = self.runtime.execution_prompt("# Task\n", root, provider=provider,
                    intent_path=root / "intent.json", intent_id="fixture", timeout_seconds=12)
                self.assertIn(self.runtime.execution_method_prompt(), prompt)
                self.assertIn("本次执行上限：12 秒", prompt)
                self.assertNotIn("scripts/kb/test-evidence.py plan", prompt)
            self.assertEqual(list(root.iterdir()), [])

    def test_distributed_authoring_has_all_four_routes_and_scope_protection(self):
        text = (ROOT / "spec/task-authoring.md").read_text(encoding="utf-8")
        self.assertIn("再全量回归", self.runtime.execution_method_prompt())
        for expected in ("new functionality", "repairs", "refactors", "documentation",
                         "without modifying", "own source root", "before optional",
                         "unique private directory", "exclusive file creation",
                         "not automatically deleted", "individual failures in compound commands"):
            self.assertIn(expected, text)

    def test_production_run_projects_frozen_report_and_keeps_failed_exit(self):
        # Reuse the real authority/control-root fixture. No test-mode and no
        # native model: a local executable captures stdin then exits 67.
        from tests.test_orchestration_r1 import DurableReportPreflightTests
        fixture = DurableReportPreflightTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        report = "guardian-program/reports/one.md"
        root, brief, task = fixture._production_fixture([report])
        before = (root / report).read_bytes()
        capture = fixture.directory / "prompt.txt"
        provider = fixture.directory / "capture-provider"
        provider.write_text(f"#!{sys.executable}\nimport sys\nfrom pathlib import Path\n"
            f"with Path({str(capture)!r}).open('x', encoding='utf-8') as stream:\n"
            "    stream.write(sys.stdin.read())\nsys.exit(67)\n", encoding="utf-8")
        provider.chmod(0o700)
        environment = {**os.environ, "SULDE_CODEX_EXE": str(provider), "SULDE_AGENT_PROVIDER": "codex"}
        environment.pop("SULDE_TEST_MODE", None)
        command = [sys.executable, "-B", str(ROOT / "scripts/kb/agent-runtime.py"),
            "run", str(root), "input-target", str(brief),
            "--brief-sha256", hashlib.sha256(brief.read_bytes()).hexdigest(),
            "--control-root", str(root / "coordinator/guardian-program"),
            "--task-definition", str(task), "--task-definition-sha256",
            hashlib.sha256(task.read_bytes()).hexdigest(), "--task-id", "T91",
            "--owned-path", report, "--timeout", "15"]
        done = subprocess.run(command, capture_output=True, text=True, encoding="utf-8",
            errors="replace", env=environment, timeout=30, check=False)
        self.assertTrue(capture.is_file(), done.stdout + done.stderr)
        prompt = capture.read_text(encoding="utf-8")
        self.assertIn('已绑定的任务报告目标（工作区相对路径）："' + report + '"', prompt)
        self.assertIn("本次执行上限：15 秒", prompt)
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual((root / report).read_bytes(), before)
        self.assertIn("status=failed", (root / ".codex-agent/input-target.status").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
