"""Execution-input contract and real CLI delivery; no business model calls."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
# The outer isolated runner removes SULDE_* inputs; use a test-only selector,
# then select the actual source before importing the established chain fixture.
SOURCE = Path(os.environ.get("EXECUTION_INPUT_TEST_SOURCE_ROOT",
    os.environ.get("SULDE_R3_SOURCE_ROOT", str(ROOT)))).resolve()
os.environ["SULDE_R3_SOURCE_ROOT"] = str(SOURCE)
from tests.test_r3_real_entry_chain import _Chain, load_runtime_module  # noqa: E402


class InputContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runtime = load_runtime_module()
        assert Path(cls.runtime.__file__).resolve() == SOURCE / "scripts/kb/agent-runtime.py"
        assert Path(cls.runtime.execution_method_prompt.__code__.co_filename).resolve() == SOURCE / "scripts/kb/execution_method.py"
        for relative in ("scripts/kb/agent-runtime.py", "scripts/kb/execution_method.py"):
            print("tested-source", relative, hashlib.sha256((SOURCE / relative).read_bytes()).hexdigest())

    def test_normal_control_pure_guidance_and_old_brief(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            brief = "# Task\nProject rule: preserve AIClient. Source: consumer.py.\n"
            prompt = self.runtime.execution_prompt(brief, root, provider="codex",
                intent_path=root / "absent-intent.json", intent_id="fixture")
            self.assertTrue(prompt.startswith(brief))
            self.assertEqual(list(root.iterdir()), [])
            self.assertIn("明确停止线、预算", prompt)
            self.assertIn("不自行 accepted", prompt)
            self.assertIn("图仅辅助定位", prompt)
            self.assertIn("不新增权限", prompt)
            self.assertIn("## 结果", prompt)

    def test_missing_project_helper_does_not_inject_a_repository_local_command(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertFalse((root / "scripts/kb/test-evidence.py").exists())
            prompt = self.runtime.execution_prompt("# New feature\n", root, provider="codex",
                intent_path=root / "absent-intent.json", intent_id="fixture")
            self.assertNotIn("scripts/kb/test-evidence.py plan", prompt)
            self.assertIn("项目已确认的测试命令", prompt)
            self.assertEqual(list(root.iterdir()), [])

    def test_method_distinguishes_new_features_from_repairs(self):
        text = self.runtime.execution_method_prompt()
        for expected in ("新增功能", "修复", "重构", "文档", "不得修改被测实现制造旧版失败"):
            self.assertIn(expected, text)

    def test_closeout_precedes_optional_work_and_preserves_incomplete(self):
        text = self.runtime.execution_method_prompt()
        for expected in ("必要验收后先收尾", "可选检查", "未完成交接", "不伪造成功"):
            self.assertIn(expected, text)

    def test_temporary_evidence_is_not_a_shared_fixed_path(self):
        text = self.runtime.execution_method_prompt()
        for expected in ("唯一临时目录", "独占创建", "不覆盖", "正式证据"):
            self.assertIn(expected, text)
        self.assertNotIn("/private/tmp/", text)


class InputDeliveryTests(unittest.TestCase):
    def test_normal_control_actual_run_without_project_tools(self):
        with tempfile.TemporaryDirectory() as directory:
            chain = _Chain(Path(directory), mode="wellbehaved")
            self.assertFalse((chain.worktree / "scripts/kb/test-evidence.py").exists())
            completed = chain.run()
            self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
            self.assertEqual(chain.probe().stdout.strip(), "ok 2")
            self.assertIn("## 结果", chain.captured_prompt())

    def test_actual_timeout_and_adapted_method_reach_stdin(self):
        with tempfile.TemporaryDirectory() as directory:
            chain = _Chain(Path(directory), mode="wellbehaved")
            completed = chain.run()
            self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
            self.assertEqual(chain.probe().stdout.strip(), "ok 2")
            prompt = chain.captured_prompt()
            self.assertIn("本次执行上限：15 秒", prompt)
            self.assertNotIn("scripts/kb/test-evidence.py plan", prompt)
            self.assertIn("必要验收后先收尾", prompt)
            self.assertIn("唯一临时目录", prompt)
            self.assertIn("目标没实现时，当前断言是否仍会通过", prompt)
            self.assertIn("实际断言与结果消费", prompt)
            self.assertIn("实验完成但收益未达标", prompt)
            self.assertFalse((chain.worktree / "scripts").exists())


if __name__ == "__main__":
    unittest.main()
