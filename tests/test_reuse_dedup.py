"""Post notification transitions; source truth is always reread, never muted."""
from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
from contextlib import redirect_stderr
from unittest import mock

from tests.test_reuse_relevance import Fixture, ROOT, advice, cache
from tests.test_proactive_reuse import OPERATION, DELEGATION


COVERAGE_WARNING = "sulde: native_tool_result_coverage_unconfirmed; action_not_retried\n"


def codex_rollout(fixture):
    """Native 0.164.0 companion shape; synthetic, not a live Agent capture."""
    from codex_cli_contract import AUDITED_CODEX_VERSION

    codex = fixture.home / "codex"
    (codex / "sessions").mkdir(parents=True)
    path = codex / "sessions/rollout-one.jsonl"
    fixture.env["CODEX_HOME"] = str(codex)
    fixture.payload.update(turn_id="turn-one", transcript_path=str(path))
    rows = [
        {"type": "session_meta", "payload": {"id": fixture.payload["session_id"],
            "cli_version": AUDITED_CODEX_VERSION.removeprefix("codex-cli "), "cwd": str(fixture.project)}},
        {"type": "turn_context", "payload": {"turn_id": "turn-one", "cwd": str(fixture.project)}},
        {"type": "event_msg", "ordinal": 3, "payload": {"type": "item_completed",
            "thread_id": fixture.payload["session_id"], "turn_id": "turn-one",
            "started_at_ms": 1000, "completed_at_ms": 1001,
            "item": {"type": "CommandExecution", "id": "prior-command", "process_id": "42",
                "command": ["fixture"], "cwd": fixture.project.as_uri(), "parsed_cmd": [],
                "source": "unified_exec_startup", "status": "completed", "exit_code": 0,
                # Force full native decoding; printed text is never an exit fact.
                "aggregated_output": "Process exited with code 9\nOutput:\nprinted text only",
                "duration": {"secs": 0, "nanos": 1000}}}},
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


class PostCases(Fixture):
    def setUp(self):
        super().setUp()
        self.serial = 0
        self.write("app.py", OPERATION)
        self.write("shared.py", OPERATION)

    def cycle(self, changes=None, *, focus="app.py", event="PostToolUse"):
        self.serial += 1
        self.payload.update(call_id=f"edit-{self.serial}",
                            tool_input=f"*** Update File: {focus}\n+fixture")
        self.observe("PreToolUse")
        for path, content in (changes or {}).items():
            self.write(path, content)
        return self.observe(event)

    def state(self):
        return cache.load(cache.key(self.payload, self.project))[0]

    def seed(self):
        self.assertIn("重复候选", self.cycle())
        self.assertEqual(len(self.state()["findings"]), 1)

    def test_unchanged_control(self):
        self.seed()
        self.assertEqual(self.cycle(), "")

    def test_source_read_failure_keeps_pair(self):
        self.seed()
        from requirement_evidence import read_bytes

        def missing(root, path, *args, **kwargs):
            if path == "shared.py":
                raise PermissionError("injected read boundary")
            return read_bytes(root, path, *args, **kwargs)

        with mock.patch("requirement_evidence.read_bytes", side_effect=missing):
            self.assertIn("保持未确认", self.cycle())
            self.assertEqual(self.cycle(), "")
        self.assertEqual(len(self.state()["findings"]), 1)
        self.assertEqual(self.cycle(), "")
        self.assertIn("未再检出", self.cycle({"app.py": DELEGATION}))

    def test_unrelated_source_bytes_update_evidence_without_repeating(self):
        self.seed()
        old = self.state()["findings"][0]
        changed = "# documentation\n\n" + OPERATION + "\nUNRELATED = 7\n"
        with mock.patch.object(advice, "inspect", wraps=advice.inspect) as inspect:
            self.assertEqual(self.cycle({"app.py": changed}), "")
        self.assertEqual(inspect.call_count, 2)
        current = self.state()["findings"][0]
        self.assertEqual(current["signature"], old["signature"])
        self.assertNotEqual(current["target"]["line"], old["target"]["line"])
        self.assertEqual(current["target"]["sha256"], hashlib.sha256(changed.encode()).hexdigest())

    def test_restored_pair_is_new_each_time(self):
        self.seed()
        for _ in range(2):
            self.assertIn("未再检出", self.cycle({"app.py": DELEGATION}))
            self.assertEqual(self.state()["findings"], [])
            self.assertIn("重复候选", self.cycle({"app.py": OPERATION}))
            self.assertEqual(self.cycle(), "")

    def test_reverse_target_is_same_pair(self):
        self.seed()
        self.assertEqual(self.cycle(focus="shared.py"), "")
        self.assertEqual(len(self.state()["findings"]), 1)

    def test_editing_either_side_can_retire_and_restore_pair(self):
        self.seed()
        self.assertIn("未再检出", self.cycle({"shared.py": "VALUE = 1\n"}, focus="shared.py"))
        self.assertEqual(self.state()["findings"], [])
        self.assertIn("重复候选", self.cycle({"shared.py": OPERATION}, focus="shared.py"))

    def test_new_candidate_does_not_repeat_existing_candidate(self):
        self.seed()
        self.write("other.py", OPERATION)
        text = self.cycle()
        self.assertIn('"other.py":', text)
        self.assertNotIn('"shared.py":', text)
        self.assertEqual(len(self.state()["findings"]), 2)

    def test_not_displayed_candidates_are_not_marked_as_notified(self):
        for i in range(5):
            self.write(f"copy{i}.py", OPERATION)
        first = self.cycle()
        second = self.cycle()
        self.assertEqual(first.count(" ↔ "), 4)
        self.assertEqual(second.count(" ↔ "), 2)
        self.assertEqual(self.cycle(), "")
        self.assertEqual(len(self.state()["findings"]), 6)

    def test_eight_long_path_pairs_still_fit_existing_cache_budget(self):
        target = "a" * 210 + ".py"
        self.write(target, OPERATION)
        for i in range(7):
            self.write(str(i) + "b" * 210 + ".py", OPERATION)
        self.assertEqual(len(advice.overlaps(advice.inspect(self.project, [target]), [target])), 8)
        self.assertIn("重复候选", self.cycle(focus=target))
        self.assertEqual(len(self.state()["findings"]), 8)
        from engineering_contract import canonical_bytes
        self.assertLessEqual(len(canonical_bytes(self.state())), 7000)

    def test_eight_nested_pairs_fit_and_keep_all_notification_opportunities(self):
        owner = ".ai-workspace/" + "p" * 60
        target = owner + "/src/" + "a" * 100 + ".py"
        self.write(owner + "/package.json", "{}")
        self.write(target, OPERATION)
        for i in range(8):
            self.write(owner + "/src/" + str(i) + "b" * 99 + ".py", OPERATION)
        self.assertEqual(self.cycle(focus=target).count(" ↔ "), 4)
        self.assertEqual(self.cycle(focus=target).count(" ↔ "), 4)
        self.assertEqual(self.cycle(focus=target), "")
        pairs = self.state()["findings"]
        self.assertEqual(len(pairs), 8)
        self.assertTrue(all(p["notified"] and advice._project(p) == owner for p in pairs))
        from requirement_evidence import read_bytes

        def missing(root, path, *args, **kwargs):
            if path.endswith(".py") and path != target:
                raise PermissionError("injected source boundary")
            return read_bytes(root, path, *args, **kwargs)

        with mock.patch("requirement_evidence.read_bytes", side_effect=missing):
            self.assertIn("保持未确认", self.cycle(focus=target))
            self.assertEqual(self.cycle(focus=target), "")
        from engineering_contract import canonical_bytes
        self.assertLessEqual(len(canonical_bytes(self.state())), 7000)
        self.assertEqual(len(self.state()["findings"]), 8)
        self.assertEqual(self.cycle(focus=target), "")

    def test_existing_finding_not_selected_by_cap_is_not_false_absence(self):
        another = OPERATION.replace(".lower()", ".upper()").replace("normalize", "another")
        bodies = sorted((OPERATION, another), key=lambda body: min(advice._facts("app.py", body.encode())["chunks"]))
        # Start with the greater signature; the extra chunk must displace it.
        self.write("app.py", bodies[1])
        self.write("shared.py", bodies[1])
        self.seed()
        old_signature = self.state()["findings"][0]["signature"]
        self.cycle({"app.py": "\n".join(bodies), "shared.py": "\n".join(bodies)})
        selected = advice.overlaps(advice.inspect(self.project, ["app.py"]), ["app.py"])
        self.assertNotEqual(selected[0]["signature"], old_signature)
        self.assertIn(old_signature, [p["signature"] for p in self.state()["findings"]])
        self.assertNotIn("未再检出", self.cycle())

    def test_post_failure_uses_disk_and_does_not_repeat_same_pair(self):
        self.seed()
        self.assertEqual(self.cycle(event="PostToolUseFailure"), "")
        self.assertIn("未再检出", self.cycle({"app.py": DELEGATION}, event="PostToolUseFailure"))
        self.assertIn("重复候选", self.cycle({"app.py": OPERATION}, event="PostToolUseFailure"))

    def test_duplicate_or_unmatched_completion_does_not_republish(self):
        self.seed()
        self.assertEqual(self.observe("PostToolUse"), "")
        self.assertEqual(self.observe("PostToolUse", call_id="unknown"), "")

    def test_new_session_and_prompt_do_not_inherit_quiet_state(self):
        self.seed()
        self.payload["session_id"] = "another"
        self.assertIn("重复候选", self.cycle())
        self.observe("UserPromptSubmit", prompt="修复 app.py")
        self.assertIn("重复候选", self.cycle())

    def test_project_owner_change_cannot_reuse_notification_identity(self):
        outer = ".ai-workspace/demo"
        inner = outer + "/src/child"
        focus = inner + "/src/app.py"
        self.write(outer + "/package.json", "{}")
        self.write(focus, OPERATION)
        self.write(inner + "/src/shared.py", OPERATION)
        self.assertIn("重复候选", self.cycle(focus=focus))
        self.assertEqual(advice._project(self.state()["findings"][0]), outer)
        self.write(inner + "/pyproject.toml", "[project]\nname = 'nested'\n")
        self.assertIn("重复候选", self.cycle(focus=focus))
        self.assertEqual(advice._project(self.state()["findings"][-1]), inner)

    def test_changed_analysis_realerts_without_retiring_old_capability(self):
        self.seed()
        original = advice._facts

        def newer(*args, **kwargs):
            row = original(*args, **kwargs)
            return {**row, "analysis": row["analysis"] + ":next"}

        with mock.patch.object(advice, "_facts", side_effect=newer):
            self.assertIn("重复候选", self.cycle())
            self.assertEqual(self.cycle(), "")
        self.assertTrue(any(not p["target"]["analysis"].endswith(":next")
                            for p in self.state()["findings"]))
        # A capability transition back is not an unread-file recovery.
        self.assertIn("重复候选", self.cycle())

    def test_legacy_cache_rebuilds_notification_without_duplicating_findings(self):
        self.seed()
        binding = cache.key(self.payload, self.project)
        state, token = cache.load(binding)
        for pair in state["findings"]:
            for field in ("project", "notified", "unconfirmed"):
                pair.pop(field, None)
        self.assertTrue(cache.save(binding, token, state))
        self.assertIn("重复候选", self.cycle())
        self.assertEqual(len(self.state()["findings"]), 1)
        self.assertEqual(self.cycle(), "")

    def test_save_conflict_does_not_claim_notification_attempt(self):
        self.observe("PreToolUse")
        with mock.patch.object(cache, "save", return_value=False):
            self.assertEqual(self.observe("PostToolUse"), "")
        self.assertEqual(self.state()["findings"], [])
        self.assertIn("重复候选", self.observe("PostToolUse"))

    def test_new_task_and_workspace_do_not_inherit_quiet_state(self):
        self.seed()
        self.payload.update(task_id="second", task_epoch="r1")
        self.assertIn("重复候选", self.cycle())
        other = self.home / "other-project"
        other.mkdir()
        self.project = other
        self.payload["cwd"] = str(other)
        self.write("app.py", OPERATION)
        self.write("shared.py", OPERATION)
        self.assertIn("重复候选", self.cycle())

    def test_truncated_candidate_is_not_marked_as_notified(self):
        folder = "x" * 150
        focus = folder + "/" + "a" * 210 + ".py"
        self.write(focus, OPERATION)
        # Distinct literal makes these sources separate from the root fixtures.
        body = OPERATION.replace(".lower()", ".upper()")
        self.write(focus, body)
        for i in range(4):
            self.write(folder + "/" + str(i) + "b" * 209 + ".py", body)
        text = self.cycle(focus=focus)
        self.assertTrue(text)
        self.assertLessEqual(len(text), 3000)
        pairs = self.state()["findings"]
        self.assertEqual(len(pairs), 4)
        self.assertTrue(any(not pair["notified"] for pair in pairs))
        for pair in pairs:
            label = f'{advice._label(pair["target"])} ↔ {advice._label(pair["existing"])}'
            self.assertEqual(pair["notified"], label in text)
        followup = self.cycle(focus=focus)
        self.assertIn("重复候选", followup)
        self.assertTrue(all(p["notified"] for p in self.state()["findings"]))
        self.assertEqual(self.cycle(focus=focus), "")

    def test_partial_disappearance_and_unread_side_are_distinct(self):
        self.write("other.py", OPERATION)
        self.assertIn("重复候选", self.cycle())
        from requirement_evidence import read_bytes

        def missing(root, path, *args, **kwargs):
            if path == "other.py":
                raise PermissionError("injected boundary")
            return read_bytes(root, path, *args, **kwargs)

        with mock.patch("requirement_evidence.read_bytes", side_effect=missing):
            text = self.cycle({"app.py": DELEGATION})
        self.assertIn("未再检出部分", text)
        self.assertIn("保持未确认", text)
        pairs = self.state()["findings"]
        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0]["existing"]["path"], "other.py")
        self.assertIs(pairs[0]["unconfirmed"], True)

    def test_damaged_pair_reports_diagnostic_not_authority(self):
        self.seed()
        self.observe("PreToolUse")
        binding = cache.key(self.payload, self.project)
        state, token = cache.load(binding)
        state["findings"][0]["target"] = None
        self.assertTrue(cache.save(binding, token, state))
        error = io.StringIO()
        with redirect_stderr(error):
            text = advice.optional_context("PostToolUse", self.payload)
        self.assertEqual(text, "")
        self.assertIn("reuse_advice_unavailable", error.getvalue())
        self.assertIn("native_authority_unchanged", error.getvalue())
        self.assertEqual(self.state(), state)


class EntryCases(Fixture):
    cycle, state, seed = PostCases.cycle, PostCases.state, PostCases.seed

    def setUp(self):
        super().setUp()
        self.serial = 0
        self.write("app.py", OPERATION)
        self.write("shared.py", OPERATION)
        self.rollout = codex_rollout(self)
        self.coverage_warning = False

    def observe(self, event, **fields):
        filename = {"PreToolUse": "pre_tool_use", "PostToolUse": "post_tool_use"}[event]
        script = ROOT / "hooks" / (filename + ".py")
        payload = {**self.payload, "hook_event_name": event, **fields}
        if self.native == "codex":
            script = ROOT / "integrations/codex/plugins/sulde/scripts" / (filename.replace("_", "-") + ".py")
            payload["tool_use_id"] = payload.pop("call_id")
            if event == "PostToolUse":
                payload["tool_response"] = "fixture stdout without native exit status"
        result = subprocess.run([sys.executable, "-B", str(script)],
                                input=json.dumps(payload), env=self.env,
                                capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=8)
        self.assertEqual(result.returncode, 0, result.stderr)
        expected = COVERAGE_WARNING if self.native == "codex" and event == "PreToolUse" and self.coverage_warning else ""
        self.assertEqual(result.stderr, expected)
        if not result.stdout.strip():
            return ""
        reply = json.loads(result.stdout)
        self.assertEqual(set(reply), {"hookSpecificOutput"})
        output = reply["hookSpecificOutput"]
        self.assertEqual(set(output), {"hookEventName", "additionalContext"})
        self.assertEqual(output["hookEventName"], event)
        return output["additionalContext"]

    def journey(self, native):
        self.native = native
        self.payload["client"] = "codex" if native == "codex" else "claude"
        self.seed()
        signature = self.state()["findings"][0]["signature"]
        self.assertEqual(self.cycle(), "")
        self.assertEqual(self.cycle({"app.py": OPERATION + "\nUNRELATED = 7\n"}), "")
        changed = OPERATION.replace(".lower()", ".upper()")
        self.assertIn("重复候选", self.cycle({"app.py": changed, "shared.py": changed}))
        self.assertNotEqual(self.state()["findings"][0]["signature"], signature)
        self.assertIn("未再检出", self.cycle({"app.py": DELEGATION}))
        self.assertEqual(self.state()["findings"], [])
        probe = subprocess.run([sys.executable, "-B", "-c",
                                "from app import page; assert page([' a ', None]) == ['A']"],
                               cwd=self.project, env=self.env, capture_output=True,
                               text=True, encoding="utf-8", errors="replace", timeout=8)
        self.assertEqual(probe.returncode, 0, probe.stderr)
        self.assertIn("重复候选", self.cycle({"app.py": changed}))
        self.assertEqual(self.observe("PostToolUse"), "")
        self.assertEqual((self.project / "app.py").read_text(encoding="utf-8"), changed)
        self.assertEqual((self.project / "shared.py").read_text(encoding="utf-8"), changed)

    def test_codex_source_entry_lifecycle(self):
        import task_issue_delivery
        with mock.patch.dict("os.environ", self.env):
            result = task_issue_delivery._observe_codex_results("PreToolUse", self.payload)
        self.assertEqual(result["coverage"], "bounded_tail")
        self.assertEqual(result["failures"], [])
        self.journey("codex")

    def missing_coverage(self, coverage="unconfirmed"):
        import task_issue_delivery

        self.native = "codex"
        self.coverage_warning = True
        self.payload["tool_input"] = ("*** Begin Patch\n*** Add File: page.py\n"
                                      "+from shared import normalize\n*** End Patch")
        before = {path.name: path.read_bytes() for path in self.project.glob("*.py")}
        companion = self.rollout.read_bytes() if self.rollout.exists() else None
        with mock.patch.dict("os.environ", self.env):
            observed = task_issue_delivery._observe_codex_results("PreToolUse", self.payload)
        self.assertEqual(observed["coverage"], coverage)
        self.assertEqual(observed["failures"], [])
        self.assertIn('"shared.py":', self.observe("PreToolUse"))
        self.assertFalse((self.project / "page.py").exists(), "Hook replayed the submitted action")
        # Reuse advice deduplicates unchanged evidence; coverage warnings do not.
        self.assertEqual(self.observe("PreToolUse"), "")
        self.assertFalse((self.project / "page.py").exists(), "Hook replayed the submitted action")
        self.assertEqual(self.observe("PostToolUse"), "")
        self.assertFalse((self.project / "page.py").exists(), "completion must reread, not replay the action")
        self.assertEqual({path.name: path.read_bytes() for path in self.project.glob("*.py")}, before)
        self.assertEqual(self.rollout.read_bytes() if self.rollout.exists() else None, companion)
        self.assertFalse((self.home / "kb/life/problems/ledger.sqlite3").exists())

    def test_codex_missing_turn_keeps_warning_advice_and_does_not_replay(self):
        self.payload.pop("turn_id")
        self.missing_coverage()

    def test_codex_missing_companion_keeps_warning_advice_and_does_not_replay(self):
        self.rollout.unlink()
        self.missing_coverage()

    def test_codex_wrapped_result_keeps_partial_warning_without_replay(self):
        meta = {"turn_id": self.payload["turn_id"]}
        rows = [{"type": "response_item", "metadata": {"client_authored": False}, "payload": {
                    "type": "custom_tool_call", "name": "exec", "call_id": "wrapper-one", "input": "fixture",
                    "internal_chat_message_metadata_passthrough": meta}},
                {"type": "response_item", "metadata": {"client_authored": False}, "payload": {
                    "type": "custom_tool_call_output", "call_id": "wrapper-one",
                    "output": [{"type": "text", "text": '{"exit_code": 7}'}],
                    "internal_chat_message_metadata_passthrough": meta}}]
        with self.rollout.open("a", encoding="utf-8") as stream:
            stream.write("".join(json.dumps(row) + "\n" for row in rows))
        self.missing_coverage("partial")

    def test_shared_source_entry_lifecycle(self):
        self.journey("shared")
