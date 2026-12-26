"""Documented Hook wire shape, not a captured live session or Agent adoption."""
import json
from pathlib import Path
import subprocess
import sys
from unittest import mock
import unittest

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.test_reuse_relevance import Fixture, ROOT, advice, cache
from tests.test_reuse_dedup import codex_rollout, COVERAGE_WARNING


BODY = '''def normalize(values):
    result = []
    for value in values:
        if value is not None:
            result.append(str(value).strip().lower())
    if not result:
        raise ValueError("empty")
    return result
'''
PATCH = "*** Begin Patch\n*** Add File: page.py\n+from z_codec import normalize\n*** End Patch"


class Project(Fixture):
    def setUp(self):
        super().setUp()
        self.write("z_codec.py", BODY)
        self.payload.pop("call_id")
        self.payload.update(tool_use_id="patch-one", tool_input={"command": PATCH})

    def check_patch(self):
        self.assertEqual(advice.targets(self.payload, self.project), ["page.py"])
        self.assertEqual(advice._submitted(self.payload, self.project),
                         {"page.py": "from z_codec import normalize"})
        self.assertIn('"z_codec.py":', self.observe("PreToolUse"))
        self.assertFalse((self.project / "page.py").exists())


class NormalControls(Project):
    def test_existing_patch_shapes(self):
        for index, value in enumerate((PATCH, {"patch": PATCH}, {"input": PATCH})):
            with self.subTest(shape=index):
                self.payload.update(session_id=str(index), tool_input=value)
                self.check_patch()

    def test_claude_write_still_uses_content(self):
        self.payload.update(client="claude", tool_name="Write", tool_input={
            "file_path": str(self.project / "page.py"), "content": "from z_codec import normalize"})
        self.check_patch()


class InputCases(Project):
    def test_documented_command_shape_has_targets_and_submitted_hints(self):
        self.check_patch()

    def test_compat_field_alias_and_line_endings(self):
        self.payload["toolInput"] = {"command": PATCH.replace("\n", "\r\n") + "\r\n"}
        del self.payload["tool_input"]
        self.check_patch()

    def test_command_is_authoritative_over_legacy_fields(self):
        self.payload["tool_input"].update(patch=PATCH.replace("page.py", "wrong.py"),
                                          input=PATCH.replace("page.py", "wrong2.py"))
        self.check_patch()

    def test_invalid_command_never_falls_back_or_scans(self):
        for value in (None, False, 1, [], {}, "", "*** Add File: page.py\n+x",
                      "echo '" + PATCH + "'", PATCH + "\n; echo ignored"):
            with self.subTest(value=value):
                self.payload["tool_input"] = {"command": value, "patch": PATCH}
                self.assertEqual(advice.targets(self.payload, self.project), [])
                self.assertEqual(advice._submitted(self.payload, self.project), {})
                with mock.patch.object(advice, "inspect", side_effect=AssertionError("unexpected scan")):
                    self.assertEqual(self.observe("PreToolUse"), "")
                self.assertFalse(cache.location().exists())

    def test_other_tools_are_not_interpreted_as_patches(self):
        for name in ("Bash", "exec_command", "exec", "mcp__external__write"):
            with self.subTest(tool=name):
                self.payload["tool_name"] = name
                with mock.patch.object(advice, "inspect", side_effect=AssertionError("unexpected scan")):
                    self.assertEqual(self.observe("PreToolUse"), "")
                self.assertFalse(cache.location().exists())

    def test_pre_post_use_tool_identity_and_fresh_file(self):
        self.check_patch()
        self.write("page.py", BODY.replace("normalize", "page"))
        self.assertEqual(self.observe("PostToolUse", session_id="other-session"), "")
        self.assertEqual(self.observe("PostToolUse", tool_use_id="other-call"), "")
        self.assertIn("重复候选", self.observe("PostToolUse"))
        self.assertEqual(self.observe("PostToolUse"), "")


class EntryCases(Project):
    def setUp(self):
        super().setUp()
        self.rollout = codex_rollout(self)
        self.coverage_warning = False

    def run_hook(self, event, host):
        stem = "pre_tool_use" if event == "PreToolUse" else "post_tool_use"
        payload = {**self.payload, "hook_event_name": event}
        if host == "codex":
            script = ROOT / "integrations/codex/plugins/sulde/scripts" / (stem.replace("_", "-") + ".py")
            command = [sys.executable, "-B", str(script)]
            if event == "PostToolUse":
                payload["tool_response"] = "fixture stdout without native exit status"
        else:
            command = [sys.executable, "-B", str(ROOT / "hooks/run_hook.py"), stem + ".py"]
        result = subprocess.run(command, input=json.dumps(payload),
                                env=self.env, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=8)
        self.assertEqual(result.returncode, 0, result.stderr)
        # The isolated Claude home intentionally has no managed environment;
        # this Python-only fixture exercises its documented host fallback.
        expected_stderr = ("sulde: hook_python_degraded; using host Python without managed dependencies\n"
                           if host == "claude" else "")
        if host == "codex" and event == "PreToolUse" and self.coverage_warning:
            expected_stderr = COVERAGE_WARNING
        self.assertEqual(result.stderr, expected_stderr)
        self.assertTrue(result.stdout.strip(), "entry returned no advisory JSON")
        body = json.loads(result.stdout)
        self.assertEqual(set(body), {"hookSpecificOutput"})
        output = body["hookSpecificOutput"]
        self.assertEqual(set(output), {"hookEventName", "additionalContext"})
        self.assertEqual(output["hookEventName"], event)
        return output["additionalContext"]

    def codex_journey(self):
        companion = self.rollout.read_bytes()
        self.assertIn('"z_codec.py":', self.run_hook("PreToolUse", "codex"))
        self.assertFalse((self.project / "page.py").exists())
        self.write("page.py", BODY.replace("normalize", "page"))
        self.assertIn("重复候选", self.run_hook("PostToolUse", "codex"))
        self.assertEqual((self.project / "page.py").read_text(encoding="utf-8"), BODY.replace("normalize", "page"))
        self.assertEqual(self.rollout.read_bytes(), companion)
        probe = subprocess.run([sys.executable, "-B", "-c",
                                "from page import page; assert page([' A ', None]) == ['a']"],
                               cwd=self.project, env=self.env, capture_output=True,
                               text=True, encoding="utf-8", errors="replace", timeout=8)
        self.assertEqual(probe.returncode, 0, probe.stderr)

    def test_codex_documented_command_pre_write_post(self):
        self.codex_journey()

    def test_codex_missing_transcript_warns_and_still_reads_actual_file(self):
        self.payload.pop("transcript_path")
        self.coverage_warning = True
        self.codex_journey()

    def test_claude_existing_write_pre_write_post(self):
        self.payload.update(client="claude", tool_name="Write", tool_input={
            "file_path": str(self.project / "page.py"), "content": "from z_codec import normalize"})
        self.assertIn('"z_codec.py":', self.run_hook("PreToolUse", "claude"))
        self.write("page.py", BODY.replace("normalize", "page"))
        self.assertIn("重复候选", self.run_hook("PostToolUse", "claude"))


if __name__ == "__main__":
    unittest.main()
