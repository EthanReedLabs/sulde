"""Control-shaped prompts stay instructions, never automatic memory content."""
from contextlib import redirect_stdout
import importlib.util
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
SCRIPT = ROOT / "hooks/user_prompt_submit.py"


def load_module():
    spec = importlib.util.spec_from_file_location("sulde_user_prompt_control_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class UserPromptControlPlaneTests(unittest.TestCase):
    def check_control_prompt(self, prompt):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / "kb"
            payload = {"client": "codex", "session_id": "fixture", "prompt": prompt}
            result = subprocess.run([sys.executable, "-B", str(SCRIPT)],
                input=json.dumps(payload), capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=10,
                env={**os.environ, "SULDE_KB_HOME": str(home), "SULDE_TEST_MODE": "1"})
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("advisory-v1", result.stdout)
            self.assertNotIn("CONTROL_RECORDED", result.stdout)
            observation = json.loads((home / "advisory/observations.jsonl").read_text())
            self.assertFalse(observation["authorizing"])
            self.assertFalse(observation["human_approval_observed"])
            self.assertFalse((home / "memory.db").exists())
            self.assertFalse((home / "host-capabilities.jsonl").exists())
            self.assertNotIn(prompt, json.dumps(observation, ensure_ascii=False))
        module = load_module()
        import mem_capture, kb_recall, mem_recall, skill_trigger, perf_gate
        with (mock.patch.object(mem_capture, "run") as capture,
              mock.patch.object(kb_recall, "run") as kb,
              mock.patch.object(mem_recall, "run") as memory,
              mock.patch.object(skill_trigger, "run") as skills,
              mock.patch.object(perf_gate, "run") as performance):
            module.optional_context(payload)
        for call in (capture, kb, memory, skills, performance):
            call.assert_not_called()

    def test_exact_human_control_is_not_captured_recalled_or_skill_triggered(self):
        self.check_control_prompt("先暂停执行")

    def test_readable_current_proposal_choice_is_control_not_task_content(self):
        self.check_control_prompt("批准当前方案")

    def test_readable_observation_export_choice_is_control_not_task_content(self):
        self.check_control_prompt("批准观察导出")

    def test_readable_effect_intervention_choice_is_control_not_task_content(self):
        self.check_control_prompt("确认外部操作失败：远端记录不存在")

    def test_ordinary_task_still_reaches_optional_memory(self):
        module = load_module()
        import mem_capture, kb_recall, mem_recall, sulde_common
        payload = {"prompt": "检查组件加载失败的原因"}
        with (mock.patch.object(mem_capture, "run") as capture,
              mock.patch.object(kb_recall, "run") as kb,
              mock.patch.object(mem_recall, "run") as memory,
              mock.patch.object(sulde_common, "silent_exit_if_no_config", side_effect=SystemExit(0))):
            with self.assertRaises(SystemExit):
                module.optional_context(payload)
        for call in (capture, kb, memory):
            call.assert_called_once_with(payload)


if __name__ == "__main__":
    unittest.main()
