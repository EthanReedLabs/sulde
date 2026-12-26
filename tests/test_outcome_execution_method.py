"""Shared method consumption at real inputs; no claim of model adherence."""
from __future__ import annotations

import contextlib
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
import execution_method as method
import guardian_advisory
from tests.test_diagnostic_prompt import isolated_env
from tests.test_r3_real_entry_chain import _Chain, load_runtime_module


class OutcomeInputTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runtime = load_runtime_module()
        assert Path(cls.runtime.execution_method_prompt.__code__.co_filename).resolve() == (
            ROOT / "scripts/kb/execution_method.py"
        )

    def test_same_helper_is_called_once_by_both_input_composers(self):
        expected = method.outcome_method()
        self.assertTrue(expected)
        self.assertLessEqual(len(expected), 800)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for provider in ("codex", "adapter:cli-jsonl-v1"):
                with self.subTest(provider=provider), mock.patch.object(
                        method, "outcome_method", wraps=method.outcome_method) as called:
                    prompt = self.runtime.execution_prompt("# Existing task\n", root,
                        provider=provider, intent_path=root / "absent.json", intent_id="fixture")
                    called.assert_called_once_with()
                    self.assertEqual(prompt.count(expected), 1)
                    self.assertEqual(prompt.count(method.goal_method()), 1)
                    self.assertEqual(list(root.iterdir()), [])
            hint = method.diagnostic_hint("进入下一步", interactive=True)
            self.assertEqual(hint, method.goal_method_anchor())
            self.assertLessEqual(len(hint), 45)

    def test_existing_cli_stdin_gets_helper_without_optional_review_mapping(self):
        with tempfile.TemporaryDirectory() as directory:
            # The local provider unconditionally performs the normal task. Its
            # output proves input transport and consumer preservation, not adoption.
            chain = _Chain(Path(directory), mode="wellbehaved")
            self.assertFalse((chain.state / "engineering.json").exists())
            done = chain.run()
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertEqual(chain.captured_prompt().count(method.outcome_method()), 1)
            self.assertEqual(chain.captured_prompt().count(method.goal_method()), 1)
            self.assertEqual(chain.probe().stdout.strip(), "ok 2")
            self.assertFalse((chain.worktree / ".ai-workspace/engineering/assistance-v1").exists())

    def test_empty_pause_and_noninteractive_omission_do_not_call_helper(self):
        with mock.patch.object(method, "outcome_method", wraps=method.outcome_method) as called:
            for prompt, interactive in (("", True), ("暂停当前任务", True),
                                        ("Cancel the current task.", True), ("你好", False)):
                with self.subTest(prompt=prompt, interactive=interactive):
                    self.assertEqual(method.diagnostic_hint(prompt, interactive=interactive), "")
            called.assert_not_called()


class HookInputTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="outcome-hook-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.project = self.base / "project"
        self.project.mkdir()
        self.env = isolated_env(self.base)

    def test_actual_codex_hook_positive_chat_and_stop_controls(self):
        entry = ROOT / "integrations/codex/plugins/sulde/scripts/user-prompt-submit.py"
        for prompt, present in (("修复配置消费者遗漏", True), ("你好", True),
                                ("", False), ("停止修复，等我确认", False)):
            with self.subTest(prompt=prompt):
                done = subprocess.run([sys.executable, "-B", str(entry)],
                    input=json.dumps({"prompt": prompt, "cwd": str(self.project),
                                      "session_id": "outcome-input"}),
                    env=self.env, capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=10, check=False)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(done.stderr, "")
                response = json.loads(done.stdout)
                self.assertEqual(set(response), {"hookSpecificOutput"})
                output = response["hookSpecificOutput"]
                self.assertEqual(set(output), {"hookEventName", "additionalContext"})
                self.assertEqual(output["hookEventName"], "UserPromptSubmit")
                self.assertEqual(output["additionalContext"].count(method.goal_method_anchor()), int(present))
                self.assertEqual(list(self.project.iterdir()), [])

    def test_helper_failure_preserves_actual_advisory_output_and_return(self):
        output, errors = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(method, "goal_method_anchor", side_effect=OSError("unavailable")), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            result = guardian_advisory.run("UserPromptSubmit", {
                "prompt": "修复消费者", "cwd": str(self.project),
                "session_id": "outcome-failure", "client": "codex",
            })
        self.assertEqual(result, 0)
        response = json.loads(output.getvalue())
        self.assertEqual(set(response), {"hookSpecificOutput"})
        self.assertIn("advisory-v1", response["hookSpecificOutput"]["additionalContext"])
        self.assertIn("diagnostic_hint_unavailable", errors.getvalue())
        self.assertEqual(list(self.project.iterdir()), [])

    def test_actual_advisory_chat_does_not_scan_sources_or_launch_processes(self):
        (self.project / "consumer.py").write_text("VALUE = 1\n", encoding="utf-8")
        # Audit the real advisory entry after imports. Source I/O and new model
        # processes are observed, not mocked away; ordinary metadata is allowed.
        code = r'''import contextlib, io, json, os, pathlib, sys
sys.path.insert(0, sys.argv[1] + "/scripts/kb")
import execution_method, guardian_advisory
project = pathlib.Path(sys.argv[2])
events = []
def audit(event, args):
    if event in {"subprocess.Popen", "socket.connect", "os.system"}:
        events.append(event)
    if event in {"open", "os.scandir", "os.listdir"} and args:
        try:
            path = pathlib.Path(os.fsdecode(args[0])).absolute()
        except (TypeError, ValueError):
            return
        if path == project or path == project / "consumer.py":
            events.append(event + ":project-source")
sys.addaudithook(audit)
output, errors = io.StringIO(), io.StringIO()
with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
    result = guardian_advisory.run("UserPromptSubmit", {
        "prompt": "你好", "cwd": str(project), "session_id": "chat-audit", "client": "codex"})
print(json.dumps({"returncode": result, "output": output.getvalue(),
                  "errors": errors.getvalue(), "events": events}))
'''
        done = subprocess.run([sys.executable, "-B", "-c", code, str(ROOT), str(self.project)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=self.env, timeout=10, check=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        observation = json.loads(done.stdout)
        self.assertEqual(observation["returncode"], 0)
        self.assertEqual(observation["errors"], "")
        self.assertEqual(observation["events"], [])
        context = json.loads(observation["output"])["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(context.count(method.goal_method_anchor()), 1)

    def test_projection_itself_has_no_io_or_process_side_effect(self):
        # Installs an irreversible process-local audit hook in a disposable child.
        code = r'''import sys
sys.path.insert(0, sys.argv[1] + "/scripts/kb")
import execution_method
execution_method.diagnostic_hint("修复")
def audit(event, args):
    if event in {"open", "os.scandir", "os.listdir", "subprocess.Popen", "socket.connect", "os.system"}:
        raise AssertionError("method side effect: " + event)
sys.addaudithook(audit)
for call in (execution_method.outcome_method, execution_method.completion_method,
             execution_method.execution_method_prompt):
    assert call()
for prompt in ("你好", "进入下一步", "修复配置", "暂停当前任务"):
    execution_method.diagnostic_hint(prompt, interactive=True)
'''
        done = subprocess.run([sys.executable, "-B", "-c", code, str(ROOT)],
            env=self.env, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=5, check=False)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


if __name__ == "__main__":
    unittest.main()
