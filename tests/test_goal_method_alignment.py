"""Goal comparison delivery and explicit outcome facts, not model adherence."""
from __future__ import annotations

import copy
import json
import subprocess
import sys
import unittest

from tests import test_diagnostic_prompt as prompt_fixture
from tests.test_goal_feedback import GoalFixture


class GoalPromptTests(unittest.TestCase):
    setUp = prompt_fixture.DiagnosticPromptTests.setUp
    invoke = prompt_fixture.DiagnosticPromptTests.invoke

    def test_native_boundaries_remain_normal(self):
        for host in prompt_fixture.ENTRIES:
            for prompt in ("你好", "开始吧", "暂停当前任务"):
                with self.subTest(host=host, prompt=prompt):
                    context = self.invoke(host, prompt)
                    if prompt == "暂停当前任务":
                        self.assertNotIn("[Sulde 目标对齐", context)

    def test_creative_task_gets_goal_comparison_before_code_condition(self):
        # Same valid prompt and actual entries on the old and candidate trees.
        # This proves coverage only; it cannot prove the model follows the advice.
        for host in prompt_fixture.ENTRIES:
            with self.subTest(host=host):
                context = self.invoke(host, "请生成自然人物的三维动画，先核人物再做动作。")
                self.assertIn("[Sulde 目标对齐]", context)
                self.assertIn("中间产物", context)
                self.assertIn("不替代原交付", context)
                self.assertNotIn("[Sulde 主动诊断", context)


class GoalOutcomeTests(GoalFixture):
    def outcome(self, relation, *resolves, produced="The current delivered artifact"):
        return {**self.review(*resolves), "outcome": {"relation": relation, "produced": produced}}

    def test_fulfilled_normal_pair_and_legacy_compatibility(self):
        self.define_goal()
        self.record(self.review(), "legacy")
        self.assertEqual(self.result()["status"], "complete")
        self.record(self.outcome("fulfills", produced="Usable output: 2"), "current")
        result = self.result()
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["goal_alignment"]["semantic_verification"], "not_inferred")
        self.assertFalse(result["accepted"])

    def test_intermediate_and_unknown_cannot_complete_the_original_goal(self):
        self.define_goal()
        for relation in ("intermediate", "unverified"):
            with self.subTest(relation=relation):
                self.record(self.outcome(relation, produced="A still frame for an animation milestone"), relation)
                result = self.result()
                self.assertEqual(result["requirement_status"], "complete")
                self.assertEqual(result["status"], "unverified")
                self.assertEqual(result["goal_alignment"]["remaining"], ["G1"])

    def test_substitute_keeps_user_concern_and_cannot_be_erased_by_legacy_review(self):
        self.define_goal()
        concern = self.record(self.concern(), "concern")
        self.record(self.outcome("substitute", concern["sha256"],
            produced="A seller preview and purchase recommendation"), "substitute")
        result = self.result()
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["goal_alignment"]["goals"][0]["pending_feedback"], [concern["sha256"]])
        self.record(self.review(concern["sha256"]), "late-legacy")
        late = self.result()
        self.assertEqual(late["status"], "incomplete")
        self.assertEqual(late["goal_alignment"]["goals"][0]["outcome_comparison"]["relation"], "substitute")
        self.record(self.outcome("fulfills", concern["sha256"]), "actual-outcome")
        self.assertEqual(self.result()["status"], "complete")

    def test_substitution_without_a_separate_concern_is_visible(self):
        self.define_goal()
        self.record(self.outcome("substitute"), "substitute")
        result = self.result()
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["goal_alignment"]["status"], "needs_revision")
        self.assertFalse(result["goal_alignment"]["business_authority"])

    def test_explicit_procurement_goal_and_reuse_are_not_keyword_classified(self):
        self.define_goal()
        self.record(self.outcome("substitute", produced="A seller preview"), "old-comparison")
        # The same evidence words are legitimate under an explicitly different
        # goal. The caller makes the semantic judgment; the reader checks scope.
        self.put("GOAL.md", "Compare complete character assets and provide purchasing advice.")
        self.definition["goals"][0].update(version="2", source=self.ref("GOAL.md"),
            description="Compare assets and purchasing options")
        self.save_definition("procurement-goal")
        review = self.review(version="2")
        self.record(review, "procurement-review")
        self.assertEqual(self.result()["status"], "complete")
        review = self.outcome("fulfills", produced="Reused an asset in the requested delivered result")
        review["goal_version"] = "2"
        self.record(review, "reuse-review")
        self.assertEqual(self.result()["status"], "complete")

    def test_source_drift_and_wrong_version_do_not_inherit_positive_support(self):
        self.define_goal()
        self.record(self.outcome("fulfills"), "supported")
        self.put("OUTPUT.txt", "Changed after the review")
        self.assertEqual(self.result()["status"], "unverified")
        review = self.outcome("fulfills")
        review["goal_version"] = "different"
        with self.assertRaisesRegex(ValueError, "current recorded goal version"):
            self.record(review, "wrong-version")

    def test_bad_outcome_does_not_publish_or_change_old_records(self):
        self.define_goal()
        before = self.history()
        for outcome in (None, [], {"relation": "approved", "produced": "x"},
                        {"relation": [], "produced": "x"},
                        {"relation": "fulfills", "produced": ""},
                        {"relation": "fulfills", "produced": "x", "accepted": True}):
            with self.subTest(outcome=outcome), self.assertRaises(ValueError):
                self.record({**self.review(), "outcome": outcome}, "bad")
            self.assertEqual(self.history(), before)

    def test_optional_goal_keeps_its_gap_without_downgrading_required_scope(self):
        self.define_goal()
        self.definition["goals"][0].update(version="2", required=False)
        self.save_definition("optional")
        review = self.outcome("substitute")
        review["goal_version"] = "2"
        self.record(review, "optional-substitute")
        result = self.result()
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["goal_alignment"]["status"], "not_required")
        self.assertEqual(result["goal_alignment"]["goals"][0]["status"], "needs_revision")

    def test_other_goal_comparison_does_not_change_unrelated_goal(self):
        self.define_goal()
        second = copy.deepcopy(self.definition["goals"][0])
        second["id"] = "G2"
        self.definition["goals"].append(second)
        self.save_definition("second")
        self.record(self.outcome("substitute"), "first-substitute")
        self.record({**self.review(), "goal_id": "G2"}, "second-legacy")
        goals = {g["id"]: g for g in self.result()["goal_alignment"]["goals"]}
        self.assertEqual(goals["G1"]["status"], "needs_revision")
        self.assertEqual(goals["G2"]["status"], "agent_assessed")

    def test_late_legacy_review_does_not_hide_stale_comparison_evidence(self):
        self.define_goal()
        self.record(self.outcome("substitute"), "comparison")
        self.put("OUTPUT.txt", "Updated after the explicit comparison")
        self.record(self.review(), "new-legacy")
        result = self.result()
        goal = result["goal_alignment"]["goals"][0]
        self.assertEqual(result["status"], "unverified")
        self.assertEqual(goal["outcome_comparison"]["relation"], "substitute")
        self.assertFalse(goal["outcome_comparison"]["source_current"])

    def test_shared_readset_drift_retracts_the_comparison(self):
        from tests.test_engineering_phase2 import verification, budget
        from requirement_evidence import FrozenReadSet
        from unittest import mock
        self.define_goal()
        self.record(self.outcome("fulfills"), "comparison")
        original = FrozenReadSet.finish
        def changed(snapshot):
            self.put("OUTPUT.txt", "Changed before the final shared readback")
            return original(snapshot)
        params = {"binding": self.binding, "paths": ["value.py"],
                  "consumers": {"value.py": ["test_value"]}}
        with mock.patch.object(FrozenReadSet, "finish", changed):
            result = verification.assemble(self.root, params, budget())
        goal = result["assembly"]["requirements"]["goal_alignment"]["goals"][0]
        self.assertEqual(goal["status"], "unverified")
        self.assertFalse(goal["outcome_comparison"]["source_current"])

    def test_retraction_retains_unresolved_user_feedback(self):
        from goal_feedback import retract
        self.define_goal()
        concern = self.record(self.concern(), "concern")
        self.record(self.outcome("fulfills"), "unrelated-review")
        alignment = self.result()["goal_alignment"]
        retract(alignment)
        self.assertEqual(alignment["status"], "needs_revision")
        self.assertEqual(alignment["goals"][0]["pending_feedback"], [concern["sha256"]])


class GoalOutcomeEntryTests(GoalFixture):
    def test_cli_mcp_closeout_keeps_outcome_comparison_without_kb_or_git(self):
        from tests.test_engineering_phase2 import ROOT
        self.define_goal()
        env = prompt_fixture.isolated_env(self.root)
        env.update(SULDE_ENGINEERING_ROOTS=json.dumps([str(self.root)]),
                   SULDE_MCP_OBSERVE_INITIALIZE="0")
        intermediate = {**self.review(), "outcome": {"relation": "intermediate", "produced": "A partial result"}}
        params = {"binding": self.binding, "request_id": "cli-outcome", "expected_revision": 1,
                  "feedback": intermediate}
        done = subprocess.run([sys.executable, "-S", "-B", str(ROOT / "scripts/kb/engineering_entry.py"),
            "record", "goal-feedback", "--root", str(self.root), "--input-json", json.dumps(params)],
            env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.result()["status"], "unverified")
        substitute = {**self.review(), "outcome": {"relation": "substitute", "produced": "A different deliverable"}}
        params.update(request_id="mcp-outcome", expected_revision=2, feedback=substitute)
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "engineering_record",
             "arguments": {"operation": "goal-feedback", "root": str(self.root), "parameters": params}}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "engineering_query",
             "arguments": {"operation": "closeout", "root": str(self.root), "parameters": {"binding": self.binding}}}},
        ]
        done = subprocess.run([sys.executable, "-S", "-B", str(ROOT / "scripts/kb/kb-mcp"),
            "--engineering-python", sys.executable], input="".join(json.dumps(r) + "\n" for r in requests),
            env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
        self.assertEqual(done.returncode, 0, done.stderr)
        responses = [json.loads(line) for line in done.stdout.splitlines()]
        recorded = json.loads(responses[1]["result"]["content"][0]["text"])["payload"]
        self.assertEqual(recorded["payload"]["outcome"]["relation"], "substitute")
        result = json.loads(responses[2]["result"]["content"][0]["text"])["payload"]
        self.assertEqual(result, self.result())
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["goal_alignment"]["goals"][0]["outcome_comparison"]["relation"], "substitute")
        self.assertFalse(result["accepted"])
        self.assertFalse((self.root / "kb").exists())


if __name__ == "__main__":
    unittest.main()
