"""Same source-bound controls on old/new code; no model or production writes."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(os.environ.get("SULDE_REUSE_TEST_ROOT", Path(__file__).resolve().parents[1])).resolve()
sys.path.insert(0, str(ROOT / "scripts/kb"))
import reuse_advice as advice
import reuse_cache as cache


class Fixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="reuse-relevance-")
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.project = self.home / "project"
        self.project.mkdir()
        self.env = {**os.environ, "HOME": str(self.home), "SULDE_HOME": str(self.home / "product"),
                    "SULDE_KB_HOME": str(self.home / "kb"), "PYTHONDONTWRITEBYTECODE": "1",
                    "SULDE_ACTIVE_RUNTIME_ROOT": str(ROOT), "SULDE_SOURCE_ROOT": str(ROOT)}
        patch = mock.patch.dict(os.environ, self.env)
        patch.start()
        self.addCleanup(patch.stop)
        self.payload = {"client": "codex", "session_id": "one", "call_id": "call-one",
                        "cwd": str(self.project), "tool_name": "apply_patch",
                        "tool_input": "*** Update File: app.py\n+placeholder"}

    def write(self, name, text):
        path = self.project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def observe(self, event, **fields):
        return advice.context(event, {**self.payload, **fields})

    def noise(self):
        for name in ("database", "base64", "shared", "common", "repository"):
            self.write(name + ".py", f"def {name}_helper():\n    return 1\n")

    def referenced(self):
        self.write("z_engine.py", "class AuthCoordinator:\n    pass\n")
        self.write("app.py", "from z_engine import AuthCoordinator\ncontroller = AuthCoordinator()\n")

    def record_focus(self):
        self.payload.update(task_id="login", task_epoch="r1")
        self.referenced()
        self.observe("PreToolUse")
        self.observe("PostToolUse")


class NormalControls(Fixture):
    def test_explicit_symbol_and_actual_entry_positive(self):
        self.referenced()
        for codex in (False, True):
            script = ROOT / ("integrations/codex/plugins/sulde/scripts/user-prompt-submit.py" if codex
                             else "hooks/user_prompt_submit.py")
            result = subprocess.run([sys.executable, "-B", str(script)],
                                    input=json.dumps({**self.payload, "prompt": "修复 AuthCoordinator 的登录逻辑"}),
                                    env=self.env, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=8)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("z_engine.py", result.stdout)
            self.assertNotIn("permissionDecision", result.stdout)

    def test_current_file_reference_positive(self):
        self.referenced()
        self.assertIn('"z_engine.py":', self.observe("PreToolUse"))

    def test_mobile_role_positive(self):
        self.write("ui/BaseActivity.kt", "open class BaseActivity {}\n")
        text = self.observe("PreToolUse", tool_input="*** Add File: ui/LoginActivity.kt\n+class LoginActivity {}")
        self.assertIn('"ui/BaseActivity.kt":', text)

    def test_empty_project_negative_no_permission_or_source_claim(self):
        text = self.observe("PreToolUse")
        self.assertNotIn("sha256=", text)
        self.assertNotIn("permissionDecision", text)
        self.assertFalse((self.project / "app.py").exists())


class RelevanceCases(Fixture):
    def test_generic_continuation_does_not_scan_or_recommend_noise(self):
        self.noise()
        for prompt in ("进入下一步", "开始吧", "继续", "continue", "next step"):
            with self.subTest(prompt=prompt), mock.patch.object(advice, "inspect", wraps=advice.inspect) as scan:
                self.assertNotIn("sha256=", self.observe("UserPromptSubmit", prompt=prompt))
                scan.assert_not_called()

    def test_name_substrings_and_public_names_not_sufficient(self):
        self.noise()
        self.write("base_activity.py", "class BaseActivity:\n    pass\n")
        # Neither a substring nor a genuine base class proves login relevance.
        text = self.observe("UserPromptSubmit", prompt="实现登录页")
        self.assertNotIn("sha256=", text)

    def test_references_outrank_unrelated_public_names(self):
        self.noise()
        self.referenced()
        text = self.observe("PreToolUse")
        self.assertIn('"z_engine.py":', text)
        for name in ("database", "base64", "shared", "common", "repository"):
            self.assertNotIn('"' + name + '.py":', text)
        self.assertIn("依据", text)

    def test_comments_and_strings_are_not_python_references(self):
        self.write("shared.py", "def normalize(value):\n    return value\n")
        self.write("app.py", '# normalize\nMESSAGE = "normalize"\ndef app():\n    return MESSAGE\n')
        self.assertNotIn('"shared.py":', self.observe("PreToolUse"))

    def test_non_python_comment_is_not_a_definition(self):
        self.write("auth/BasePage.kt", "// class BasePage is planned, not implemented\n")
        text = self.observe("PreToolUse", tool_input="*** Add File: auth/LoginPage.kt\n+class LoginPage {}")
        self.assertNotIn('"auth/BasePage.kt":', text)
        self.write("auth/BasePage.kt", "// implementation follows\nopen class BasePage {}\n")
        text = self.observe("PreToolUse", tool_input="*** Add File: auth/LoginPage.kt\n+class LoginPage {}")
        self.assertIn('"auth/BasePage.kt":2', text)

    def test_ordinary_english_instructions_are_not_explicit_symbols(self):
        self.write("shared.py", "def implement():\n    return 1\ndef service():\n    return 2\n")
        text = self.observe("UserPromptSubmit", prompt="implement a shared service")
        self.assertNotIn("sha256=", text)
        # An explicitly quoted identifier remains a valid search instruction.
        self.assertIn('"shared.py":', self.observe("UserPromptSubmit", prompt="fix \x60service\x60"))

    def test_python_local_value_is_not_external_call(self):
        self.write("shared.py", "def response():\n    return 1\n")
        self.write("app.py", "def app(response):\n    return response\n")
        self.assertNotIn('"shared.py":', self.observe("PreToolUse"))

    def test_mobile_same_role_does_not_mean_different_feature(self):
        self.write("auth/BasePage.kt", "open class BasePage {}\n")
        self.write("auth/BasePaymentPage.kt", "open class BasePaymentPage {}\n")
        self.write("billing/BasePage.kt", "open class BasePage {}\n")
        text = self.observe("PreToolUse", tool_input="*** Add File: auth/LoginPage.kt\n+class LoginPage {}")
        self.assertIn('"auth/BasePage.kt":', text)
        self.assertNotIn('"auth/BasePaymentPage.kt":', text)
        self.assertNotIn('"billing/BasePage.kt":', text)

    def test_shared_ancestor_does_not_establish_feature_relationship(self):
        for prefix in ("features", "src/main/java/com/acme"):
            with self.subTest(prefix=prefix):
                self.write(prefix + "/auth/BasePage.kt", "open class BasePage {}\n")
                self.write(prefix + "/billing/BasePage.kt", "open class BasePage {}\n")
                text = self.observe("PreToolUse", tool_input="*** Add File: " + prefix +
                                    "/auth/LoginPage.kt\n+class LoginPage {}")
                self.assertIn('"' + prefix + '/auth/BasePage.kt":', text)
                self.assertNotIn('"' + prefix + '/billing/BasePage.kt":', text)

    def test_backtick_string_not_a_reference_but_actual_call_is(self):
        self.write("billing/coordinator.ts", "class AuthCoordinator {}\n")
        path = self.write("auth/page.ts", "const message = \x60AuthCoordinator\x60;\n")
        self.payload["tool_input"] = "*** Update File: auth/page.ts\n+const version = 2;"
        self.assertNotIn('"billing/coordinator.ts":', self.observe("PreToolUse"))
        path.write_text("const coordinator = new AuthCoordinator();\n")
        self.assertIn('"billing/coordinator.ts":', self.observe("PreToolUse"))

    def test_submitted_symbol_is_hint_not_written_fact(self):
        self.noise()
        self.write("z_engine.py", "class AuthCoordinator:\n    pass\n")
        self.payload["tool_input"] = "*** Add File: app.py\n+from z_engine import AuthCoordinator\n+controller = AuthCoordinator()"
        text = self.observe("PreToolUse")
        self.assertIn('"z_engine.py":', text)
        self.assertIn("待提交", text)
        self.assertFalse((self.project / "app.py").exists())
        self.assertEqual(self.observe("PostToolUse"), "")

    def test_explicit_path_prompt_finds_local_role(self):
        self.write("auth/BasePage.kt", "open class BasePage {}\n")
        self.write("billing/BasePage.kt", "open class BasePage {}\n")
        text = self.observe("UserPromptSubmit", prompt="实现 auth/LoginPage.kt")
        self.assertIn('"auth/BasePage.kt":', text)
        self.assertNotIn('"billing/BasePage.kt":', text)

    def test_same_explicit_task_continuation_rereads_scope(self):
        self.record_focus()
        self.noise()
        text = self.observe("UserPromptSubmit", prompt="继续")
        self.assertIn('"z_engine.py":', text)
        self.assertNotIn('"shared.py":', text)
        state, _ = cache.load(cache.key(self.payload, self.project))
        self.assertEqual(state["pending"], {})

    def test_source_drift_prevents_continuation_adoption(self):
        self.record_focus()
        self.write("app.py", "print('another task')\n")
        self.assertNotIn("sha256=", self.observe("UserPromptSubmit", prompt="继续"))

    def test_other_identity_or_unbound_task_never_reuses_scope(self):
        self.record_focus()
        self.noise()
        other = self.home / "other"
        other.mkdir()
        (other / "shared.py").write_text("class SharedThing:\n    pass\n")
        for name in ("app.py", "z_engine.py"):
            (other / name).write_bytes((self.project / name).read_bytes())
        for change in ({"task_id": "other"}, {"task_epoch": "r2"}, {"session_id": "two"},
                       {"client": "claude"}, {"cwd": str(other)}, {"task_id": ""}, {"task_epoch": ""}):
            with self.subTest(change=change):
                # Each identity test starts with independently valid source and
                # scope; earlier input invalidation cannot make later tests pass.
                self.record_focus()
                self.observe("PreToolUse")
                self.assertNotIn("sha256=", self.observe("UserPromptSubmit", prompt="继续", **change))

    def test_cache_has_no_raw_prompt_or_submitted_source(self):
        self.record_focus()
        self.observe("UserPromptSubmit", prompt="继续")
        raw = (cache.location() / "delivery.json").read_text()
        for private in (str(self.project), "controller = AuthCoordinator", "继续", '"login"', '"one"'):
            self.assertNotIn(private, raw)


class BoundaryControls(Fixture):
    def test_cancel_retires_scope_and_pending_call(self):
        self.record_focus()
        self.observe("PreToolUse")
        self.assertEqual(self.observe("UserPromptSubmit", prompt="暂停"), "")
        self.assertEqual(self.observe("PostToolUse"), "")
        with mock.patch.object(advice, "inspect", wraps=advice.inspect) as scan:
            self.assertEqual(self.observe("UserPromptSubmit", prompt="继续"), "")
            scan.assert_not_called()

    def test_missing_scope_source_does_not_fall_back_to_public_names(self):
        self.record_focus()
        (self.project / "app.py").unlink()
        self.noise()
        self.assertEqual(self.observe("UserPromptSubmit", prompt="继续"), "")

    def test_input_switch_during_scan_does_not_publish_or_keep_scope(self):
        self.record_focus()
        original = advice.inspect

        def switching(*args, **kwargs):
            result = original(*args, **kwargs)
            self.observe("UserPromptSubmit", prompt="现在讨论其他事情")
            return result

        with mock.patch.object(advice, "inspect", side_effect=switching):
            self.assertEqual(self.observe("UserPromptSubmit", prompt="继续"), "")
        state, _ = cache.load(cache.key(self.payload, self.project))
        self.assertNotIn("scope", state)

    def test_cache_conflict_keeps_new_boundary_without_reviving_post(self):
        self.record_focus()
        self.observe("PreToolUse")
        with mock.patch.object(cache, "save", return_value=False):
            self.assertEqual(self.observe("UserPromptSubmit", prompt="继续"), "")
        self.assertEqual(self.observe("PostToolUse"), "")

    def test_unreadable_scope_returns_diagnostic_not_permission_decision(self):
        self.record_focus()
        with mock.patch.object(advice, "inspect", side_effect=OSError("fixture read failure")):
            text = advice.optional_context("UserPromptSubmit", {**self.payload, "prompt": "继续"})
        self.assertEqual(text, "")
        state, _ = cache.load(cache.key(self.payload, self.project))
        self.assertEqual(state["pending"], {})
        self.assertNotIn("scope", state)

    def test_actual_prompt_entries_do_not_leak_generic_candidates(self):
        self.noise()
        for codex in (False, True):
            script = ROOT / ("integrations/codex/plugins/sulde/scripts/user-prompt-submit.py" if codex
                             else "hooks/user_prompt_submit.py")
            result = subprocess.run([sys.executable, "-B", str(script)],
                                    input=json.dumps({**self.payload, "prompt": "进入下一步"}),
                                    env=self.env, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=8)
            self.assertEqual(result.returncode, 0, result.stderr)
            for name in ("database", "base64", "shared", "common", "repository"):
                self.assertNotIn('"' + name + '.py"', result.stdout)
            self.assertNotIn("permissionDecision", result.stdout)


if __name__ == "__main__":
    unittest.main()
