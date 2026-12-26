"""Normal pairs and boundary injections; no business model or production state."""
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest import mock

from tests import test_engineering_phase2 as fixture

ROOT = fixture.ROOT
entry, evidence, closeout = fixture.entry, fixture.evidence, fixture.closeout
budget, digest = fixture.budget, fixture.digest


class GoalFixture(unittest.TestCase):
    setUp = fixture.Project.setUp
    put = fixture.Project.put
    sha = fixture.Project.sha
    produce = fixture.Project.produce
    view = fixture.Project.view

    def define_goal(self, *, produce=True):
        if produce:
            self.assertEqual(self.produce()[0], 0)
        self.put("GOAL.md", "Show a usable outcome, not only the internal VALUE constant.")
        self.put("FEEDBACK.md", "The constant is correct, but the requested output is missing.")
        self.put("REVIEW.md", "Reviewed the output artifact against the stated outcome.")
        self.put("OUTPUT.txt", "Usable output: 2")
        self.definition["goals"] = [{"id": "G1", "version": "1", "required": True,
            "description": "A usable output", "acceptance": "The output communicates the requested value.",
            "source": self.ref("GOAL.md"), "requirement_ids": ["R1"]}]
        return self.save_definition("definition")

    def ref(self, path):
        return {"path": path, "sha256": self.sha(path)}

    def history(self):
        return evidence.receipts(self.root, self.binding, budget())

    def save_definition(self, request):
        return evidence.record(self.root, self.binding, "requirements", request, len(self.history()),
                               self.definition, budget())

    def concern(self):
        return {"goal_id": "G1", "goal_version": "1", "kind": "concern",
                "source": self.ref("FEEDBACK.md"), "summary": "Requested output is missing.", "origin": "user_reported"}

    def review(self, *resolves, version="1"):
        return {"goal_id": "G1", "goal_version": version, "kind": "review",
                "source": self.ref("REVIEW.md"), "summary": "The output now communicates the requested value.",
                "assessment": "agent_supported", "evidence": [self.ref("OUTPUT.txt")],
                "resolves": list(resolves), "method_change": "Check delivered output, not only a constant test."}

    def record(self, payload, request):
        return entry.evaluate("record", "goal-feedback", {"binding": self.binding, "request_id": request,
            "expected_revision": len(self.history()), "feedback": payload}, root=self.root, budget=budget())["payload"]

    def result(self):
        return entry.evaluate("query", "closeout", {"binding": self.binding}, root=self.root, budget=budget())["payload"]


class GoalFeedbackTests(GoalFixture):
    def test_legacy_normal_pair(self):
        self.assertEqual(self.produce()[0], 0)
        result = closeout.assess(self.view())
        self.assertEqual(result["status"], "complete")
        self.assertNotIn("goal_alignment", result)
        self.assertFalse(result["accepted"])

    def test_green_assertions_do_not_prove_goal(self):
        self.define_goal()
        result = self.result()
        self.assertEqual(result["requirement_status"], "complete")
        self.assertEqual(result["status"], "unverified")
        self.assertEqual(self.view()["requirements"][0]["assessment"], "supported")

    def test_supported_review_and_explicit_resolution_pair(self):
        self.define_goal()
        concern = self.record(self.concern(), "concern")
        self.assertEqual(self.result()["status"], "incomplete")
        self.record(self.review(concern["sha256"]), "review")
        result = self.result()
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["goal_alignment"]["status"], "agent_assessed")
        self.assertEqual(result["goal_alignment"]["human_acceptance"], "not_inferred")
        self.assertFalse(result["accepted"])

    def test_new_concern_and_unreferenced_concern_are_not_silently_resolved(self):
        self.define_goal()
        self.record(self.review(), "initial-review")
        self.assertEqual(self.result()["status"], "complete")
        concern = self.record(self.concern(), "later-concern")
        self.record(self.review(), "unrelated-positive-review")
        result = self.result()
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["goal_alignment"]["goals"][0]["pending_feedback"], [concern["sha256"]])
        self.assertEqual(result["requirement_status"], "complete")

    def test_stale_evidence_pair(self):
        self.define_goal()
        concern = self.record(self.concern(), "concern")
        self.record(self.review(concern["sha256"]), "review")
        self.assertEqual(self.result()["status"], "complete")
        self.put("OUTPUT.txt", "Changed since review")
        self.assertEqual(self.result()["status"], "incomplete")
        self.assertEqual(self.view()["requirements"][0]["assessment"], "supported")
        self.record(self.review(concern["sha256"]), "current-review")
        self.assertEqual(self.result()["status"], "complete")

    def test_goal_version_change_requires_new_review(self):
        self.define_goal()
        concern = self.record(self.concern(), "concern")
        self.record(self.review(concern["sha256"]), "review")
        self.definition["goals"][0]["version"] = "2"
        self.definition["goals"][0]["acceptance"] = "The value and unit are explicit."
        self.save_definition("new-definition")
        self.assertEqual(self.result()["status"], "incomplete")
        with self.assertRaisesRegex(ValueError, "current recorded goal version"):
            self.record(self.review(concern["sha256"]), "old-review")
        self.record(self.review(concern["sha256"], version="2"), "new-review")
        self.assertEqual(self.result()["status"], "complete")

    def test_optional_only_goal_does_not_downgrade_required_completion(self):
        self.define_goal()
        self.definition["goals"][0].update(required=False, version="2")
        self.save_definition("optional-goal")
        result = self.result()
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["goal_alignment"]["status"], "not_required")
        self.assertEqual(result["goal_alignment"]["goals"][0]["status"], "unverified")
        concern = self.record({**self.concern(), "goal_version": "2"}, "optional-concern")
        self.assertEqual(self.result()["status"], "complete")
        self.assertEqual(self.result()["goal_alignment"]["goals"][0]["pending_feedback"], [concern["sha256"]])
        self.record(self.review(concern["sha256"], version="2"), "optional-review")
        result = self.result()
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["goal_alignment"]["goals"][0]["status"], "agent_assessed")

    def test_goal_removal_and_inline_omission_do_not_erase_concern(self):
        self.define_goal()
        concern = self.record(self.concern(), "concern")
        inline = copy.deepcopy(self.definition)
        del inline["goals"]
        with self.assertRaisesRegex(ValueError, "latest recorded goal"):
            entry.evaluate("query", "closeout", {"binding": self.binding, "definition": inline}, root=self.root, budget=budget())
        self.definition = inline
        self.save_definition("removed-goals")
        result = self.result()
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["goal_alignment"]["unmatched_feedback"], [concern["sha256"]])

    def test_same_version_cannot_rewrite_goal_even_after_removal(self):
        self.define_goal()
        old = copy.deepcopy(self.definition)
        self.definition["goals"] = []
        self.save_definition("remove")
        self.definition = old
        self.definition["goals"][0]["acceptance"] = "Only format matters now."
        with self.assertRaisesRegex(ValueError, "new version"):
            self.save_definition("rewrite")

    def test_task_isolation_and_explicit_same_task_continuation(self):
        self.define_goal()
        self.record(self.concern(), "concern")
        other = {**self.binding, "task_id": "other"}
        result = entry.evaluate("query", "closeout", {"binding": other}, root=self.root, budget=budget())["payload"]
        self.assertEqual(result["reason"], "requirements_missing")
        with self.assertRaisesRegex(ValueError, "current recorded goal"):
            evidence.record(self.root, other, "goal-feedback", "cross-task", 0, self.concern(), budget())
        same = {**self.binding, "caller_instance": "explicit-successor"}
        result = entry.evaluate("query", "closeout", {"binding": same}, root=self.root, budget=budget())["payload"]
        self.assertEqual(result["status"], "incomplete")

    def test_forged_acceptance_and_unknown_resolution_are_rejected(self):
        self.define_goal()
        for payload in ({**self.review(), "assessment": "human_accepted"},
                        {**self.concern(), "accepted": True}, self.review(digest("unknown"))):
            before = len(self.history())
            with self.assertRaises(ValueError):
                self.record(payload, "invalid")
            self.assertEqual(len(self.history()), before)

    def test_record_failure_and_retry_pair(self):
        self.define_goal()
        original = len(self.history())
        target, method = evidence.os, "rename"
        if os.name == "nt":
            from windows_secure_store import Directory
            target, method = Directory, "publish"
        with mock.patch.object(target, method, side_effect=OSError("injected publication failure")):
            with self.assertRaises(OSError):
                self.record(self.concern(), "write")
        self.assertEqual(len(self.history()), original)
        first = self.record(self.concern(), "write")
        self.assertEqual(first, self.record(self.concern(), "write"))
        self.assertEqual(len(self.history()), original + 1)
        with self.assertRaisesRegex(ValueError, "identity conflict"):
            self.record({**self.concern(), "summary": "different"}, "write")
        with self.assertRaisesRegex(ValueError, "revision conflict"):
            evidence.record(self.root, self.binding, "goal-feedback", "stale-cas", 0, self.concern(), budget())

    def test_corrupt_history_is_not_old_green(self):
        self.define_goal()
        review = self.record(self.review(), "review")
        directory = self.root / evidence._store(self.root, self.binding)
        path = next(directory.glob(f"{review['revision']:08d}-*.json"))
        path.write_text("{}", encoding="utf-8")
        result = entry.safe_evaluate("query", "closeout", {"binding": self.binding}, root=self.root, budget=budget())
        self.assertEqual(result["status"], "unavailable")
        self.assertFalse(result["business_authority"])

    def test_no_mapping_query_is_readonly(self):
        before = sorted(p.relative_to(self.root).as_posix() for p in self.root.rglob("*"))
        self.assertIsNone(entry.managed_observation(self.root, None))
        result = entry.evaluate("query", "closeout", root=self.root, budget=budget())
        self.assertEqual(result["payload"]["reason"], "task_mapping_missing")
        self.assertEqual(before, sorted(p.relative_to(self.root).as_posix() for p in self.root.rglob("*")))

    def test_source_change_during_query_retracts_positive_review(self):
        self.define_goal()
        self.record(self.review(), "review")
        self.assertEqual(self.result()["status"], "complete")
        original, injected = evidence.read_bytes, []
        def changed(root, path, *args, **kwargs):
            raw = original(root, path, *args, **kwargs)
            if path == "OUTPUT.txt" and not injected:
                injected.append(True)
                self.put(path, "Changed after first read")
            return raw
        with mock.patch.object(evidence, "read_bytes", side_effect=changed):
            result = self.result()
        self.assertTrue(injected)
        self.assertEqual(result["status"], "unverified")

    def test_reading_goal_cannot_publish_mechanical_evidence_checked_too_early(self):
        self.define_goal()
        self.record(self.review(), "review")
        self.assertEqual(self.result()["status"], "complete")
        original, injected = evidence.read_bytes, []
        def changed(root, path, *args, **kwargs):
            raw = original(root, path, *args, **kwargs)
            if path == "GOAL.md" and not injected:
                injected.append(True)
                self.put("value.py", "VALUE = 3\n")
            return raw
        with mock.patch.object(evidence, "read_bytes", side_effect=changed):
            result = self.result()
        self.assertTrue(injected)
        self.assertEqual(result["requirement_status"], "unverified")
        self.assertEqual(result["status"], "unverified")

    def test_concurrent_feedback_publication_is_not_old_green(self):
        self.define_goal()
        self.record(self.review(), "review")
        self.assertEqual(self.result()["status"], "complete")
        original, injected = evidence.read_bytes, []
        def appended(root, path, *args, **kwargs):
            raw = original(root, path, *args, **kwargs)
            if path == "OUTPUT.txt" and not injected:
                injected.append(True)
                self.record(self.concern(), "concurrent-concern")
            return raw
        with mock.patch.object(evidence, "read_bytes", side_effect=appended):
            result = entry.safe_evaluate("query", "closeout", {"binding": self.binding}, root=self.root, budget=budget())
        self.assertTrue(injected)
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(self.result()["status"], "incomplete")

    def test_unsafe_and_missing_sources_do_not_publish(self):
        self.define_goal()
        (self.root / "alias.md").symlink_to(self.root / "FEEDBACK.md")
        for path in ("alias.md", "missing.md", "../outside.md"):
            payload = {**self.concern(), "source": {"path": path, "sha256": self.sha("FEEDBACK.md")}}
            with self.subTest(path=path), self.assertRaises((OSError, ValueError)):
                self.record(payload, "invalid-source")
        self.assertEqual(len(self.history()), 1)

    def test_assistance_keeps_goal_gap_separate_from_passed_test(self):
        import execution_assistance
        self.define_goal()
        self.record(self.concern(), "concern")
        plan = execution_assistance.query(self.root, {"binding": self.binding}, budget())
        self.assertIn("ambiguous_requirement", plan["proposal"]["reasons"])
        self.assertEqual(plan["units"][0]["unit"], "R1")
        self.assertFalse(plan["agent_behavior_verified"])

    def test_assembly_retracts_goal_support_on_shared_snapshot_drift(self):
        from requirement_evidence import FrozenReadSet
        self.define_goal()
        self.record(self.review(), "review")
        original = FrozenReadSet.finish
        def changed(snapshot):
            self.put("OUTPUT.txt", "Changed immediately before assembly recheck")
            return original(snapshot)
        params = {"binding": self.binding, "paths": ["value.py"], "consumers": {"value.py": ["test_value"]}}
        with mock.patch.object(FrozenReadSet, "finish", changed):
            result = fixture.verification.assemble(self.root, params, budget())
        alignment = result["assembly"]["requirements"]["goal_alignment"]
        self.assertEqual(alignment["status"], "unverified")
        self.assertEqual(alignment["goals"][0]["status"], "unverified")

    def test_handoff_keeps_goal_pending_without_authority(self):
        self.define_goal()
        self.record(self.concern(), "concern")
        handoff = closeout.prepare_handoff(self.view(), {"task_id": "next", "slug": "next",
            "output": "next.md", "request_id": "next"}, budget_refs=[], unknown_effects=[])
        self.assertEqual(handoff["remaining"], [])
        self.assertEqual(handoff["goal_alignment"]["remaining"], ["G1"])
        self.assertFalse(handoff["authority_transferred"])
        self.assertFalse(handoff["execution_started"])


class GoalFeedbackEntryTests(GoalFixture):
    # Entry tests are selected explicitly, after the injection suite.
    def test_cli_mcp_record_query_parity_without_git_or_kb(self):
        self.define_goal()
        params = {"binding": self.binding, "request_id": "entry-concern", "expected_revision": 1,
                  "feedback": self.concern()}
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "SULDE_KB_HOME": str(self.root / "missing-kb"),
               "SULDE_ENGINEERING_ROOTS": json.dumps([str(self.root)]), "SULDE_MCP_OBSERVE_INITIALIZE": "0"}
        done = subprocess.run([sys.executable, "-S", "-B", str(ROOT / "scripts/kb/engineering_entry.py"),
            "record", "goal-feedback", "--root", str(self.root), "--input-json", json.dumps(params)],
            env=env, capture_output=True, text=True, encoding="utf-8", errors='replace', timeout=10)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        received = json.loads(done.stdout)["payload"]
        before = {p.relative_to(self.root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                  for p in self.root.rglob("*") if p.is_file()}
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
            env=env, capture_output=True, text=True, encoding="utf-8", errors='replace', timeout=10)
        self.assertEqual(done.returncode, 0, done.stderr)
        responses = [json.loads(line) for line in done.stdout.splitlines()]
        self.assertEqual(json.loads(responses[1]["result"]["content"][0]["text"])["payload"], received)
        self.assertEqual(json.loads(responses[2]["result"]["content"][0]["text"])["payload"], self.result())
        after = {p.relative_to(self.root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in self.root.rglob("*") if p.is_file()}
        self.assertEqual(before, after)
        self.assertFalse((self.root / "missing-kb").exists())

    def test_local_initialization_and_managed_observation_use_same_goal_view(self):
        self.define_goal(produce=False)
        definition = {k: v for k, v in self.definition.items() if k != "binding"}
        seed = {"schema": "sulde-local-task-v1", "caller_instance": "interactive",
                "adapter": "cli", "task_version": "1", "definition_sha256": digest("local-task")}
        first = entry.evaluate("record", "requirements", {"local_task": seed, "request_id": "init",
            "expected_revision": 0, "definition": definition}, root=self.root, budget=budget())
        self.binding = first["binding"]
        self.record(self.concern(), "concern")
        self.put("mapping.json", json.dumps({"binding": self.binding}))
        observed = entry.managed_observation(self.root, "mapping.json", task_id=self.binding["task_id"])
        self.assertEqual(observed["payload"]["status"], "incomplete")
        self.assertEqual(observed["payload"]["goal_alignment"]["goals"][0]["pending_feedback"],
                         self.result()["goal_alignment"]["goals"][0]["pending_feedback"])
        self.assertEqual(first["task_identity"]["identity_source"], "local")
        self.assertIsNone(first["task_identity"]["native_session"])
