"""Review counterexamples at real storage, input and terminal boundaries."""
from pathlib import Path
from types import SimpleNamespace
import hashlib
import json
import os
import subprocess
import sys
import unittest

from tests import test_task_issue_delivery as base_tests
import task_issues
import task_issue_delivery as delivery
from managed_advisory import AdvisorySession


class DeliveryReviewTests(unittest.TestCase):
    setUp = base_tests.TaskIssueDeliveryTests.setUp
    prepare = base_tests.TaskIssueDeliveryTests.prepare
    rows = base_tests.TaskIssueDeliveryTests.rows

    def test_other_boundary_cannot_erase_execution_dedup(self):
        initial = self.prepare()
        delivery.finish(initial)
        prompt = self.prepare("UserPromptSubmit")
        self.assertTrue(prompt["context"])
        delivery.finish(prompt)
        for _ in range(3):
            tool = self.prepare("PreToolUse")
            self.assertEqual(tool["context"], "")
            delivery.finish(tool)
        self.assertEqual(self.rows()[0]["status"], "open")

    def test_boundary_dedup_survives_actual_hook_process_restart(self):
        outputs = []
        for event in ("PostToolUse", "UserPromptSubmit", "PreToolUse", "PreToolUse"):
            result = subprocess.run([sys.executable, "-B", str(base_tests.ROOT / "scripts/kb/guardian_advisory.py"), event],
                input=json.dumps(self.payload), env=os.environ.copy(), capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=8)
            self.assertEqual(result.returncode, 0, result.stderr)
            outputs.append(result.stdout)
        self.assertIn("Sulde 问题提示", outputs[0])
        self.assertIn("Sulde 问题提示", outputs[1])
        self.assertEqual(outputs[2:], ["", ""])

    def test_suppressed_prefix_does_not_hide_next_pending_issue(self):
        target = delivery.target_from_payload(self.payload)
        for number in range(4):
            task_issues.record_issue(self.home, target=target, request_id="backlog-" + str(number),
                kind="execution_failure", invariant="result_not_verified", summary="Needs outcome review")
        ordered = task_issues.query_issues(self.home, target=target, limit=4)["issues"]
        for number, row in enumerate(ordered[:3]):
            task_issues.record_delivery(self.home, target=target, issue_id=row["id"],
                occurrence_id=row["occurrence_id"], request_id="suppress-" + str(number),
                state="unknown" if number == 0 else "received", transport_scope="runtime_stdout")
        notice = self.prepare("PreToolUse")
        self.assertIn(ordered[3]["id"], notice["context"])
        for row in ordered[:3]:
            self.assertNotIn(row["id"], notice["context"])
        self.assertEqual(len(self.rows()), 4)

    def reviewed_issue(self, *, root, home, target, request="reviewed"):
        proof = root / "issue-proof.txt"
        proof.write_text("checked expected result\n", encoding="utf-8")
        row = task_issues.record_issue(home, target=target, request_id=request,
            kind="outcome_violation", invariant="settings_preserved", summary="Settings continuity concern")["issue"]
        task_issues.record_disposition(home, target=target, issue_id=row["id"],
            occurrence_id=row["occurrence_id"], request_id=request + "-review", state="reviewed",
            assessment="agent_supported", summary="Evidence references checked",
            evidence=[{"kind": "result", "path": proof.name, "sha256": hashlib.sha256(proof.read_bytes()).hexdigest()}], root=root)
        return row, proof

    def test_managed_summary_checks_current_workspace_review_evidence(self):
        workspace = self.workspace.resolve()
        contract = {"intent_id": "review-task", "workspace_root": str(workspace)}
        guard = AdvisorySession(self.root / "unused", contract, provider="generic",
                                normalizer=lambda *_a, **_kw: [], issue_home=self.home)
        guard.prepare_issue_input(workspace, task_id="task-a", task_version="v1")
        _, proof = self.reviewed_issue(root=workspace, home=self.home, target=guard.issue_target)
        current = guard.issue_summary()
        self.assertEqual(current["review_coverage"], "current")
        self.assertEqual(current["unresolved"], 0)
        proof.write_text("changed after review\n", encoding="utf-8")
        changed = guard.issue_summary()
        self.assertEqual(changed["reviews"][0]["validity"], "stale")
        self.assertGreater(changed["unresolved"], 0)

    def test_actual_success_with_stale_review_remains_an_observation(self):
        from tests.test_r3_real_entry_chain import _Chain, load_runtime_module
        from requirement_evidence import workspace_key
        runtime = load_runtime_module()
        chain = _Chain((self.root / "review-chain").resolve(), mode="wellbehaved")
        args = SimpleNamespace(owned_path=None, task_definition=None, task_id="embed", brief=chain.brief)
        task_bytes, _, _, _, _ = runtime.read_task_authority(args, chain.worktree, self.root,
            brief_origin="local_reuse", test_mode=True)
        contract = runtime.extract_brief_summary(
            chain.brief, chain.worktree, slug="embed",
            brief_text=chain.brief.read_text(encoding="utf-8"),
        )
        target = task_issues.make_target(adapter="managed:codex", workspace_key=workspace_key(chain.worktree),
            session_id="managed:" + contract["intent_id"], task_id="embed",
            task_version=hashlib.sha256(task_bytes).hexdigest())
        _, proof = self.reviewed_issue(root=chain.worktree, home=chain.state / "test-kb-home", target=target)
        proof.write_text("changed after review\n", encoding="utf-8")
        result = chain.run()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        summary = json.loads((chain.state / "embed.guardian.json").read_text(encoding="utf-8"))
        self.assertGreater(summary["task_issues"]["unresolved"], 0)
        inbox = list((chain.state / "test-kb-home/experience/inbox").glob("*.json"))
        self.assertEqual(len(inbox), 1)
        row = json.loads(inbox[0].read_text(encoding="utf-8"))
        self.assertEqual(row["record"]["problem_type"], "managed_run_observations")
        self.assertEqual(row["record"]["outcome"], "inconclusive")
        self.assertEqual(row["facts"]["status"], "success")


if __name__ == "__main__":
    unittest.main()
