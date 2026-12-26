from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
ADAPTER_DIR = ROOT / "integrations" / "codex" / "plugins" / "sulde" / "scripts"
ADAPTER = ADAPTER_DIR / "user-prompt-submit.py"


def load_adapter():
    original_sys_path = list(sys.path)
    sys.path.insert(0, str(ADAPTER_DIR))
    try:
        spec = importlib.util.spec_from_file_location("test_codex_user_prompt_adapter_module", ADAPTER)
        if spec is None or spec.loader is None:
            raise RuntimeError("unable to load Codex UserPromptSubmit adapter")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path[:] = original_sys_path


class CodexUserPromptAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="codex-adapter-")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.kb_home = self.base / "kb"
        self.sulde_home = self.base / "sulde"
        self.codex_home = self.base / "codex"
        self.env_patch = mock.patch.dict(
            "os.environ",
            {
                "HOME": str(self.base),
                "USERPROFILE": str(self.base),
                "CODEX_HOME": str(self.codex_home),
                "SULDE_HOME": str(self.sulde_home),
                "SULDE_KB_HOME": str(self.kb_home),
                "SULDE_VERBOSE_GUIDANCE": "0",
                "SULDE_SOURCE_ROOT": str(ROOT),
            },
            clear=False,
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def run_adapter(self, prompt: str, completed=None, error=None, environment=None):
        before_path = list(sys.path)
        module = load_adapter()
        self.assertEqual(sys.path, before_path)
        stdout = io.StringIO()
        stderr = io.StringIO()
        payload = json.dumps({"cwd": str(ROOT), "sessionId": "thread", "prompt": prompt})
        if error is not None:
            runner = mock.Mock(side_effect=error)
        else:
            runner = mock.Mock(return_value=completed)
        env = {
            "HOME": str(self.base),
            "USERPROFILE": str(self.base),
            "CODEX_HOME": str(self.codex_home),
            "SULDE_HOME": str(self.sulde_home),
            "SULDE_KB_HOME": str(self.kb_home),
            "SULDE_VERBOSE_GUIDANCE": "0",
        }
        if environment:
            env.update(environment)
        with (
            mock.patch.object(module, "run_runtime", runner),
            mock.patch.object(sys, "stdin", io.StringIO(payload)),
            mock.patch.dict("os.environ", env, clear=False),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            exit_code = module.main()
        output = json.loads(stdout.getvalue())
        context = output["hookSpecificOutput"]["additionalContext"]
        return exit_code, context, stderr.getvalue(), runner.call_args

    def test_missing_payload_session_uses_current_codex_thread(self) -> None:
        module = load_adapter()
        payload = json.dumps({"cwd": str(ROOT), "prompt": "continue"})
        with (
            mock.patch.object(sys, "stdin", io.StringIO(payload)),
            mock.patch.dict(
                "os.environ",
                {"CODEX_THREAD_ID": "thread-from-host"},
                clear=False,
            ),
        ):
            normalized = module._payload()

        self.assertEqual(normalized["session_id"], "thread-from-host")

    def test_ordinary_prompt_runtime_failure_is_visible_but_non_blocking(self) -> None:
        completed = subprocess.CompletedProcess([], 7, "", "runtime failed\n")

        exit_code, context, stderr, _ = self.run_adapter("continue", completed=completed)

        self.assertEqual(exit_code, 0)
        self.assertIn("advisory-v1", context)
        self.assertIn("prompt_advice_unavailable", stderr)
        self.assertIn("runtime failed", stderr)

    def test_native_only_text_prompt_runtime_failure_is_non_blocking(self) -> None:
        completed = subprocess.CompletedProcess([], 7, "", "runtime failed\n")

        exit_code, context, stderr, _ = self.run_adapter(
            "批准当前方案",
            completed=completed,
        )

        self.assertEqual(exit_code, 0)
        self.assertIn("用户已有明确授权", context)
        self.assertIn("native_authority_unchanged", stderr)
        self.assertNotIn("CONTROL_NOT_RECORDED", context)

    def test_native_only_text_prompt_does_not_require_a_receipt_marker(self) -> None:
        completed = subprocess.CompletedProcess([], 0, "[sulde intent] ACTIVE", "")

        exit_code, context, _, _ = self.run_adapter(
            "批准当前方案",
            completed=completed,
        )

        self.assertEqual(exit_code, 0)
        self.assertIn("advisory-v1", context)
        self.assertTrue(context.endswith("[sulde intent] ACTIVE"))

    def test_control_prompt_with_receipt_marker_succeeds(self) -> None:
        digest = "c" * 64
        completed = subprocess.CompletedProcess(
            [],
            0,
            (
                "[sulde intent] CONTROL_RECORDED action=approve-proposal "
                f"target={digest} receipt={'d' * 64} provider=codex session=thread.\n"
                "[sulde intent] ACTIVE"
            ),
            "",
        )

        exit_code, context, _, call = self.run_adapter(
            "批准当前方案",
            completed=completed,
            environment={"SULDE_HOOK_OBSERVATION_SOURCE": "synthetic_smoke"},
        )

        self.assertEqual(exit_code, 0)
        self.assertIn("CONTROL_RECORDED", context)
        forwarded = json.loads(call.kwargs["input_text"])
        self.assertEqual(forwarded["client"], "codex")
        self.assertEqual(forwarded["session_id"], "thread")
        self.assertEqual(forwarded["sulde_observation_source"], "synthetic_smoke")

    def test_native_only_text_prompt_timeout_is_non_blocking(self) -> None:
        exit_code, context, stderr, _ = self.run_adapter(
            "批准当前方案",
            error=subprocess.TimeoutExpired(cmd="hook", timeout=115),
        )

        self.assertEqual(exit_code, 0)
        self.assertIn("advisory-v1", context)
        self.assertIn("TimeoutExpired", stderr)
        self.assertIn("native_authority_unchanged", stderr)

    def test_pause_and_external_attestation_preserve_agent_responsibility_on_failure(self) -> None:
        for prompt in ("先暂停修改", "确认外部操作失败：远端记录不存在", "授权重试外部操作"):
            with self.subTest(prompt=prompt):
                code, context, stderr, call = self.run_adapter(
                    prompt, error=OSError("runtime unavailable"),
                )
                self.assertEqual(code, 0)
                self.assertIn("明确拒绝须尊重", context)
                self.assertIn("未知结果先核对", context)
                self.assertIn("native_authority_unchanged", stderr)
                self.assertEqual(json.loads(call.kwargs["input_text"])["prompt"], prompt)

    def test_control_text_is_forwarded_without_sulde_authorization_or_receipt_dependency(self) -> None:
        prompts = (
            "先暂停修改", "确认意图并恢复", "批准当前方案", "拒绝当前方案",
            "批准意图提案 " + "a" * 64, "批准观察导出", "拒绝观察导出",
            "确认当前意图", "拒绝当前意图", "授权重试外部操作",
            "批准事件 " + "b" * 64, "示例：先暂停修改",
        )
        for prompt in prompts:
            with self.subTest(prompt=prompt):
                code, context, _, call = self.run_adapter(
                    prompt, completed=subprocess.CompletedProcess([], 0, "", ""),
                )
                self.assertEqual(code, 0)
                self.assertIn("超时/提示非授权", context)
                self.assertIn("用户已有明确授权范围直接继续", context)
                self.assertNotIn("CONTROL_RECORDED", context)
                self.assertEqual(json.loads(call.kwargs["input_text"])["prompt"], prompt)

    def test_pause_accepts_persisted_reason_as_receipt_target(self) -> None:
        completed = subprocess.CompletedProcess(
            [],
            0,
            (
                "[sulde intent] CONTROL_RECORDED action=pause "
                f"target=用户明确暂停 receipt={'f' * 64} provider=codex session=thread.\n"
                "[sulde intent] PAUSED"
            ),
            "",
        )

        exit_code, context, _, _ = self.run_adapter(
            "先暂停修改",
            completed=completed,
        )

        self.assertEqual(exit_code, 0)
        self.assertIn("CONTROL_RECORDED action=pause", context)


if __name__ == "__main__":
    unittest.main()
