"""Actual managed CLI -> helper CLI -> old report consumer, with a local provider."""
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests.test_r3_real_entry_chain import _Chain, REPORT, load_runtime_module

ROOT = Path(__file__).resolve().parents[1]


class ReportEvidenceEntryTests(unittest.TestCase):
    def test_optional_helper_import_failure_keeps_normal_prompt(self):
        runtime = load_runtime_module()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            kwargs = dict(provider="codex", intent_path=root / "unused", intent_id="test")
            normal = runtime.execution_prompt("original business task", root, **kwargs)
            with patch.dict(sys.modules, {"report_evidence": None}):
                degraded = runtime.execution_prompt("original business task", root, **kwargs,
                    report_evidence_context=dict(binding_path=".codex-agent/task.task-binding.json",
                        binding_sha256="a" * 64, ledger_path=".codex-agent/task.run.jsonl"))
            self.assertEqual(degraded, normal)
            self.assertEqual(list(root.iterdir()), [])

    def test_guidance_is_host_neutral_optional_and_writes_nothing(self):
        runtime = load_runtime_module()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for provider in ("codex", "claude", "adapter:generic"):
                kwargs = dict(provider=provider, intent_path=root / "unused", intent_id="test")
                self.assertNotIn("报告助手前缀", runtime.execution_prompt("task", root, **kwargs))
                prompt = runtime.execution_prompt("task", root, **kwargs,
                    report_evidence_context=dict(binding_path=".codex-agent/task.task-binding.json",
                        binding_sha256="a" * 64, ledger_path=".codex-agent/task.run.jsonl"))
                prefix = next(line.split("：", 1)[1] for line in prompt.splitlines()
                              if line.startswith("报告助手前缀："))
                self.assertIn("report_evidence.py", shlex.split(prefix)[2])
                self.assertIn("不为了补字段重跑", prompt)
                self.assertEqual(list(root.iterdir()), [])

    def entry(self, failure=False):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        chain = _Chain(Path(temporary.name), mode="wellbehaved")
        capture = chain.tmp / "helper-result.json"
        template = REPORT.replace(next(line for line in REPORT.splitlines() if line.startswith("✅")), "EVIDENCE_LINE")
        code = f"""#!{sys.executable}
import json, os, shlex, subprocess, sys
from pathlib import Path
root = Path(os.environ['SULDE_R3_WORKTREE'])
prompt = sys.stdin.read()
Path({str(chain.prompt_capture)!r}).write_text(prompt, encoding='utf-8')
prefix = next(line.split('：', 1)[1] for line in prompt.splitlines() if line.startswith('报告助手前缀：'))
(root / 'value.py').write_text('VALUE = 2\\n', encoding='utf-8')
argv = [sys.executable, '-B', 'consumer.py'] if not {failure!r} else [sys.executable, '-c', 'raise SystemExit(8)']
completed = subprocess.run(shlex.split(prefix) + ['run', '--input', 'value.py', '--input', 'consumer.py',
    '--timeout', '5', '--', *argv], capture_output=True, text=True, encoding='utf-8')
result = json.loads(completed.stdout)
Path({str(capture)!r}).write_text(json.dumps(result), encoding='utf-8')
report = {template!r}.replace('EVIDENCE_LINE', result.get('report_line') or '❌ 检查没有通过')
args = sys.argv[1:]
Path(args[args.index('--output-last-message') + 1]).write_text(report, encoding='utf-8')
print('{{"type":"done"}}')
"""
        chain.executable.write_text(code, encoding="utf-8")
        done = chain.run()
        self.assertTrue(capture.is_file(), done.stdout + done.stderr)
        return chain, done, json.loads(capture.read_text(encoding="utf-8"))

    def test_actual_managed_run_uses_one_check_and_unchanged_report_parser(self):
        chain, done, result = self.entry()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(result["status"], "ready", result)
        self.assertEqual(chain.probe().stdout.strip(), "ok 2")
        self.assertEqual(len(list(chain.state.glob("report-evidence/*/*/evidence.json"))), 1)
        # Re-check even test-mode's report with the real execution binding enforced.
        runtime = load_runtime_module()
        artifact = json.loads((chain.state / "embed.task-binding.json").read_text(encoding="utf-8"))
        contract = {**runtime.report_contract_for_brief("task"),
                    "enforce_current_execution_binding": True,
                    "execution_binding_sha256": artifact["binding_sha256"]}
        report = (chain.state / "embed.last.md").read_text(encoding="utf-8")
        self.assertTrue(runtime.task_report_verdict(report, contract)["passed"])

    def test_zero_provider_exit_does_not_hide_failed_check(self):
        chain, done, result = self.entry(failure=True)
        self.assertEqual(result["exit_code"], 8, result)
        self.assertIsNone(result["report_line"])
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("status=failed", (chain.state / "embed.status").read_text(encoding="utf-8"))


class ReportEvidenceDistributionTests(unittest.TestCase):
    def test_both_staged_runtimes_include_and_execute_helper(self):
        with tempfile.TemporaryDirectory() as directory:
            for target in ("codex", "claude"):
                with self.subTest(target=target):
                    artifact = Path(directory) / target
                    staged = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/release/stage_plugin.py"),
                        "--target", target, "--output", str(artifact)],
                        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
                    self.assertEqual(staged.returncode, 0, staged.stdout + staged.stderr)
                    runtime = artifact / "plugins/sulde/runtime" if target == "codex" else artifact
                    self.assertEqual((runtime / "scripts/kb/report_evidence.py").read_bytes(),
                                     (ROOT / "scripts/kb/report_evidence.py").read_bytes())
                    done = subprocess.run([sys.executable, "-B", "-m", "unittest",
                        "tests.test_report_evidence", "tests.test_report_evidence_entry.ReportEvidenceEntryTests",
                        "tests.test_interactive_evidence"],
                        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
                        env={**os.environ, "SULDE_R3_SOURCE_ROOT": str(runtime),
                             "SULDE_REPORT_EVIDENCE_SOURCE_ROOT": str(runtime),
                             "SULDE_ENGINEERING_SOURCE_ROOT": str(runtime), "PYTHONDONTWRITEBYTECODE": "1"})
                    self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                    print("staged report evidence:", target, done.stderr.strip())
                    # External-boundary injection on the disposable package only:
                    # a missing optional helper must leave the real business entry usable.
                    helper = runtime / "scripts/kb/report_evidence.py"
                    helper.rename(helper.with_suffix(".disabled"))
                    degraded = subprocess.run([sys.executable, "-B", "-m", "unittest",
                        "tests.test_execution_input_adaptation.InputDeliveryTests.test_normal_control_actual_run_without_project_tools"],
                        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
                        env={**os.environ, "SULDE_R3_SOURCE_ROOT": str(runtime), "PYTHONDONTWRITEBYTECODE": "1"})
                    self.assertEqual(degraded.returncode, 0, degraded.stdout + degraded.stderr)
                    print("missing optional helper:", target, degraded.stderr.strip())


if __name__ == "__main__":
    unittest.main()
