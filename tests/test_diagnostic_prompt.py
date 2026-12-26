"""Prompt delivery, not Agent adherence. Optional source override enables A/B."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SOURCE = Path(os.environ.get("SULDE_PROMPT_TEST_SOURCE") or Path(__file__).resolve().parents[1])
SHORT = "[Sulde 目标对齐]"
DETAIL = "[Sulde 主动诊断；"
ENTRIES = {
    "codex": ("integrations/codex/plugins/sulde/scripts/user-prompt-submit.py",),
    "claude": ("hooks/user_prompt_submit.py",),
    "advisory": ("scripts/kb/guardian_advisory.py", "UserPromptSubmit"),
}


def isolated_env(base):
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("SULDE_", "CLAUDE_", "CODEX_"))
           or key.startswith("SULDE_ISOLATED_TEST_")}
    guard_path = os.environ.get("PYTHONPATH", "") if "SULDE_ISOLATED_TEST_RUN_ID" in env else ""
    env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=guard_path, SULDE_SOURCE_ROOT=str(SOURCE),
               SULDE_HOME=str(base / "home"), SULDE_KB_HOME=str(base / "kb"))
    return env


class DiagnosticPromptTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="diagnostic-prompt-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.project = self.base / "project"
        self.project.mkdir()
        self.env = isolated_env(self.base)

    def invoke(self, entry, prompt):
        relative, *args = ENTRIES[entry]
        done = subprocess.run([sys.executable, "-B", str(SOURCE / relative), *args],
            input=json.dumps({"prompt": prompt, "cwd": str(self.project),
                              "session_id": "isolated-prompt",
                              "client": "codex" if entry == "codex" else "claude"}),
            capture_output=True, text=True, encoding="utf-8", errors='replace', env=self.env, timeout=10)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stderr, "")
        if entry == "claude":
            context = done.stdout
        else:
            output = json.loads(done.stdout)
            self.assertEqual(set(output), {"hookSpecificOutput"})
            value = output["hookSpecificOutput"]
            self.assertEqual(set(value), {"hookEventName", "additionalContext"})
            self.assertEqual(value["hookEventName"], "UserPromptSubmit")
            context = value["additionalContext"]
        self.assertIn("advisory-v1", context)
        self.assertNotIn("permissionDecision", context)
        self.assertEqual(list(self.project.iterdir()), [])
        self.assertLessEqual(len(context), 8192)
        return context

    def test_existing_explicit_repair_normal_pair(self):
        # Must pass unchanged on the old source too; establishes a working fixture.
        for entry in ENTRIES:
            for prompt in ("修复登录过期后无法继续的问题", "Fix the login recovery bug."):
                with self.subTest(entry=entry, prompt=prompt):
                    context = self.invoke(entry, prompt)
                    self.assertEqual(context.count(DETAIL), 1)
                    self.assertIn("query diagnosis", context)
                    self.assertIn("--input-json '<paths/symbols>'", context)
                    self.assertIn("送达不证明遵循，绿测不证明完整闭环。", context)

    def test_completion_method_arrives_before_work_without_scan_or_authority(self):
        for entry in ENTRIES:
            with self.subTest(entry=entry):
                context = self.invoke(entry, "进入下一步")
                self.assertIn("[Sulde 目标对齐]", context)
                self.assertIn("保原目标/质量", context)
                self.assertIn("不替代原交付", context)
                self.assertIn("续接不改", context)
                self.assertIn("明确拒绝须尊重", context)
                self.assertIn("超时/提示非授权", context)
                self.assertIn("未知结果先核对", context)
                self.assertNotIn("permissionDecision", context)
                self.assertLessEqual(len(context.strip()), 140)

    def test_symptom_continue_chat_and_readonly_matrix(self):
        cases = (
            ("凭证过期后页面一直转圈，用户没办法回到原操作", False),
            ("订单超过100笔就显示不完整", False),
            ("The login page keeps spinning after the token expires.", False),
            ("进入下一步", False), ("continue the approved task", False),
            ("你好", False), ("只分析这次故障，不修改代码", True),
            ("Diagnose only; do not edit code.", True),
        )
        for entry in ENTRIES:
            for prompt, detail in cases:
                with self.subTest(entry=entry, prompt=prompt):
                    context = self.invoke(entry, prompt)
                    self.assertEqual(context.count(SHORT), 1)
                    self.assertEqual(context.count(DETAIL), int(detail))
                    if detail:
                        self.assertIn("只读任务只分析", context)
                    else:
                        self.assertLessEqual(len(context.strip()), 160)
        # Existing observations may persist metadata, but no new authority or source data.
        rows = [json.loads(line) for line in
                (self.base / "kb/advisory/observations.jsonl").read_text().splitlines()]
        self.assertTrue(rows)
        self.assertTrue(all(not row["authorizing"] for row in rows))
        self.assertTrue(all("prompt" not in row for row in rows))
        self.assertFalse((self.base / "kb/intent").exists())

    def test_explicit_pause_cancel_suppress_both_hints(self):
        for entry in ENTRIES:
            for prompt in ("停止修复，等我确认", "取消当前修复。", "先暂停修改",
                           "Pause the repair; wait for my confirmation.", "Cancel the current task."):
                with self.subTest(entry=entry, prompt=prompt):
                    context = self.invoke(entry, prompt)
                    self.assertNotIn(DETAIL, context)
                    self.assertNotIn(SHORT, context)

    def test_stop_sentence_normal_pair(self):
        for entry in ENTRIES:
            for prompt in ("Cancel.", "Cancel. Wait before fixing the bug.",
                           "停止修复，等我确认"):
                with self.subTest(entry=entry, prompt=prompt):
                    context = self.invoke(entry, prompt)
                    self.assertNotIn(DETAIL, context)
                    self.assertNotIn(SHORT, context)

    def test_member_access_is_not_a_stop_sentence(self):
        for entry in ENTRIES:
            for name in ("cancel", "pause", "stop"):
                prompt = name + ".currentTask() has a bug; please fix it."
                with self.subTest(entry=entry, prompt=prompt):
                    context = self.invoke(entry, prompt)
                    self.assertEqual(context.count(SHORT), 1)
                    self.assertEqual(context.count(DETAIL), 1)

    def test_leading_whitespace_preserves_stop_sentence(self):
        for entry in ENTRIES:
            for prefix in ("\n", "\r\n", " \t\n"):
                for prompt in ("停止修复，等我确认", "Cancel. Wait before fixing the bug."):
                    with self.subTest(entry=entry, prefix=prefix, prompt=prompt):
                        context = self.invoke(entry, prefix + prompt)
                        self.assertNotIn(DETAIL, context)
                        self.assertNotIn(SHORT, context)

    def test_examples_negation_and_business_cancel_are_not_task_controls(self):
        for entry in ENTRIES:
            for prompt in ('请解释“停止修复，等我确认”的含义，不修改代码',
                           '示例：取消当前修复。现在请排查问题',
                           '不要停止修复', '取消按钮失效，请修复',
                           'Explain "stop fixing"; debug only.', 'Do not stop fixing the bug.'):
                with self.subTest(entry=entry, prompt=prompt):
                    context = self.invoke(entry, prompt)
                    self.assertIn(SHORT, context)
                    self.assertIn(DETAIL, context)

    def test_optional_hint_failure_preserves_advice_and_reuse(self):
        # Fault injection at the optional producer, not a replacement Hook output.
        code = '''import io, json, runpy, sys
from unittest.mock import patch
sys.path.insert(0, sys.argv[1] + "/scripts/kb")
import execution_method, guardian_advisory, reuse_advice
sys.stdin = io.StringIO(json.dumps({"prompt": "修复超时", "cwd": sys.argv[2]}))
with patch.object(execution_method, "diagnostic_hint", side_effect=ImportError("unavailable")), \\
     patch.object(reuse_advice, "optional_context", return_value="reuse-still-delivered"):
    if sys.argv[3] == "claude":
        sys.argv = [sys.argv[1] + "/hooks/user_prompt_submit.py"]
        runpy.run_path(sys.argv[0], run_name="__main__")
    else:
        raise SystemExit(guardian_advisory.run("UserPromptSubmit"))
'''
        for entry in ("claude", "advisory"):
            with self.subTest(entry=entry):
                done = subprocess.run([sys.executable, "-B", "-c", code, str(SOURCE),
                                       str(self.project), entry], env=self.env,
                    capture_output=True, text=True, encoding="utf-8", errors='replace', timeout=10)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertIn("advisory-v1", done.stdout)
                self.assertIn("reuse-still-delivered", done.stdout)
                self.assertIn("diagnostic_hint_unavailable", done.stderr)
                self.assertNotIn("permissionDecision", done.stdout)

    def test_pure_hint_is_bounded_no_io_and_detailed_api_remains_optional(self):
        code = '''import sys
sys.path.insert(0, sys.argv[1] + "/scripts/kb")
from execution_method import diagnostic_hint
diagnostic_hint("修复")  # import-only warmup; the calls below must not touch projects
def check(event, args):
    if event in {"open", "os.scandir", "subprocess.Popen", "os.mkdir", "os.remove", "os.rename"}:
        raise AssertionError("hint I/O: " + event)
sys.addaudithook(check)
for prompt in ("你好", "进入下一步", "订单超过100笔", "修复超时", "停止修复，等我确认",
               "x" * 100000, None, {}, 4):
    hint = diagnostic_hint(prompt, interactive=True)
    assert len(hint) < 2500, len(hint)
assert diagnostic_hint("continue the approved task") == ""
assert diagnostic_hint(None, interactive=True) == ""
assert diagnostic_hint("停止修复，等我确认") == ""
assert "query diagnosis" in diagnostic_hint("修复超时")
'''
        done = subprocess.run([sys.executable, "-B", "-c", code, str(SOURCE)], env=self.env,
            capture_output=True, text=True, encoding="utf-8", errors='replace', timeout=5)
        self.assertEqual(done.returncode, 0, done.stderr)


if __name__ == "__main__":
    unittest.main()
