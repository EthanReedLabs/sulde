"""V2 work-node facts, not model intelligence; real git and actual receipt IO."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/kb"))
import prediction_checkpoint as pc
from engineering_contract import EvaluationBudget, task_binding
from requirement_evidence import workspace_key


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        for name in ("a.py", "b.py", "basis.py"):
            (self.root / name).write_text("VALUE = 1\n", encoding="utf-8")
        for args in (["init", "-q"], ["add", "."], ["-c", "user.name=test", "-c", "user.email=t@t", "commit", "-qm", "base"]):
            subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True)
        self.oid = subprocess.check_output(["git", "-C", str(self.root), "rev-parse", "HEAD"], text=True, encoding="utf-8", errors="replace").strip()
        self.binding = task_binding(project_key="project", workspace_key=workspace_key(self.root), task_id="task",
            task_version="1", definition_sha256="a" * 64, caller_instance="same-run", adapter="test")
        self.definition = {"baseline": self.oid, "timing": "before_change", "expectations": [
            {"path": "a.py", "role": "required_change", "due_node": "after_logical_change_complete"},
            {"path": "b.py", "role": "conditional_change", "due_node": "after_logical_change_complete"},
            {"path": "basis.py", "role": "basis_only", "due_node": "after_logical_change_complete"}]}
        self.revision = 0

    def budget(self):
        return EvaluationBudget(time.monotonic() + 2)

    def record(self, op, data, request=None):
        result = pc.record(self.root, self.binding, op, {"request_id": request or "r" + str(self.revision),
            "expected_revision": self.revision, "data": data}, self.budget())
        self.revision = result.get("revision", self.revision)
        return result

    def open(self):
        return self.record("prediction", {"action": "open", "definition": self.definition})

    def query(self, **changes):
        return pc.checkpoint(self.root, self.binding, {"trigger": "after_logical_change_complete",
                            "prediction_version": 1, **changes}, self.budget())

    def injected_checkpoint(self, change, *, on_open=1):
        self.open()
        (self.root / "a.py").write_text("VALUE = 2\n", encoding="utf-8")
        self.assertEqual(self.query()["suggestion"], "as_predicted")
        armed = {"enabled": True, "opens": 0, "fired": False}

        def boundary(event, args):
            if event == "open" and armed["enabled"] and args[0] == "a.py":
                armed["opens"] += 1
                if armed["opens"] == on_open:
                    armed["fired"] = True
                    change()

        sys.addaudithook(boundary)
        try:
            result = self.record("checkpoint", {"prediction_version": 1,
                "trigger": "after_logical_change_complete"}, "racing-node")
        finally:
            armed["enabled"] = False
        self.assertTrue(armed["fired"], "the external file-boundary injection must occur")
        return result

    def assert_stale_without_receipt(self, result):
        self.assertEqual(result.get("status"), "stale", result)
        self.assertIsNone(result.get("suggestion"))
        self.assertFalse(result["persisted"])
        self.assertEqual(len(pc.rows(self.root, self.binding, self.budget())), 1)

    def test_new_member_during_checkpoint_is_not_persisted_as_current(self):
        result = self.injected_checkpoint(lambda: (self.root / "outside.py").write_text("NEW=1\n", encoding="utf-8"))
        self.assert_stale_without_receipt(result)
        fresh = self.query()
        self.assertEqual(fresh["suggestion"], "larger_than_predicted")
        self.assertIn("outside.py", fresh["facts"]["changed_paths"])

    def test_deleted_member_during_checkpoint_invalidates_observation(self):
        self.assert_stale_without_receipt(self.injected_checkpoint(lambda: (self.root / "b.py").unlink()))
        self.assertIn("b.py", self.query()["facts"]["changed_paths"])

    def test_renamed_member_during_checkpoint_invalidates_observation(self):
        self.assert_stale_without_receipt(self.injected_checkpoint(
            lambda: (self.root / "b.py").rename(self.root / "renamed.py")))
        self.assertEqual(self.query()["facts"]["changed_paths"], ["a.py", "b.py", "renamed.py"])

    def test_content_change_during_second_read_invalidates_observation(self):
        self.assert_stale_without_receipt(self.injected_checkpoint(
            lambda: (self.root / "a.py").write_text("VALUE = 3\n", encoding="utf-8"), on_open=2))
        self.assertEqual(self.query()["suggestion"], "as_predicted")

    def test_observer_log_growth_does_not_change_business_identity(self):
        result = self.injected_checkpoint(lambda: (self.root / ".ai-workspace/observer.json").write_text("{}", encoding="utf-8"))
        self.assertTrue(result["persisted"])
        self.assertEqual(result["payload"]["suggestion"], "as_predicted")
        self.assertEqual(self.query()["facts_sha256"], result["payload"]["facts_sha256"])

    def test_no_prediction_query_and_record_do_not_create_ledger(self):
        before = sorted(self.root.rglob("*"))
        self.assertEqual(self.query()["status"], "absent")
        self.assertEqual(self.record("checkpoint", {"trigger": "after_logical_change_complete"})["status"], "absent")
        self.assertEqual(sorted(self.root.rglob("*")), before)

    def test_due_nodes_and_same_path_new_contents(self):
        self.open()
        self.assertEqual(self.query(trigger="before_expensive_operation")["suggestion"], "as_predicted")
        self.assertEqual(self.query()["due_gaps"], ["a.py"])
        (self.root / "a.py").write_text("VALUE = 2\n", encoding="utf-8")
        first = self.record("checkpoint", {"trigger": "after_logical_change_complete", "prediction_version": 1})
        self.assertEqual(first["payload"]["suggestion"], "as_predicted")
        self.assertEqual(first["payload"]["semantic_completion"], "unverified")
        (self.root / "a.py").write_text("VALUE = 3\n", encoding="utf-8")
        later = self.query()
        self.assertEqual(later["node_delta"], ["a.py"])
        self.assertNotEqual(later["facts_sha256"], first["payload"]["facts_sha256"])

    def test_basis_drift_rejects_verdict_but_expected_edits_do_not(self):
        self.open()
        (self.root / "a.py").write_text("VALUE = 2\n", encoding="utf-8")
        self.assertEqual(self.query()["status"], "checked")
        (self.root / "basis.py").write_text("VALUE = 2\n", encoding="utf-8")
        self.assertEqual(self.query()["status"], "stale")
        self.assertIsNone(self.query()["suggestion"])

    def test_cas_retry_close_and_identity(self):
        opened = self.open()
        self.assertEqual(self.record("prediction", {"action": "open", "definition": self.definition}, "r0"), opened)
        with self.assertRaisesRegex(ValueError, "conflict"):
            self.record("prediction", {"action": "close"}, "r0")
        foreign = {**self.binding, "caller_instance": "other-run"}
        self.assertEqual(pc.checkpoint(self.root, foreign, {"prediction_version": 1}, self.budget())["status"], "unavailable")
        self.record("prediction", {"action": "close"})
        self.assertEqual(self.query()["status"], "closed")
        with self.assertRaises(ValueError):
            self.record("prediction", {"action": "revise", "definition": self.definition})

    def test_simplification_and_outcome_are_not_independent_verification(self):
        self.open()
        node = self.record("checkpoint", {"trigger": "after_logical_change_complete", "prediction_version": 1})
        judgment = self.record("judgment", {"checkpoint_sha256": node["sha256"],
            "disposition": "reasonable_simplification", "reason": "Existing implementation meets this requirement; separate probe attached."})
        self.assertEqual(judgment["payload"]["evidence_status"], "agent_statement")
        path = self.root / "probe.json"
        path.write_text('{"exit_code":0}', encoding="utf-8")
        result = self.record("feedback-outcome", {"checkpoint_sha256": node["sha256"], "references": [
            {"path": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}]})
        self.assertEqual(result["payload"]["evidence_status"], "referenced_not_independently_verified")

    def test_repeated_node_must_not_replay_old_facts_as_current(self):
        self.open()
        data = {"trigger": "after_logical_change_complete", "prediction_version": 1}
        first = self.record("checkpoint", data, "node")
        self.assertEqual(self.record("checkpoint", data, "node"), first)
        (self.root / "a.py").write_text("VALUE = 2\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "old facts"):
            self.record("checkpoint", data, "node")
        second = self.record("checkpoint", data, "node-new-facts")
        self.assertNotEqual(first["payload"]["facts_sha256"], second["payload"]["facts_sha256"])

    def test_method_guidance_shares_total_budget_and_never_truncates_command(self):
        from execution_method import execution_method_prompt
        # The staged plugin nests deeper than the checkout. Source-only input
        # checks previously missed loss of the whole pull hint at this boundary.
        staged = "/staged/" + "package-" * 12 + "/plugins/sulde/runtime/scripts/kb/engineering_entry.py"
        for entry, mapping in ((str(ROOT / "scripts/kb/engineering_entry.py"), ".codex-agent/engineering.json"),
                               (staged, "mapping.json")):
            with self.subTest(entry=entry):
                hint = pc.prompt_guidance(mapping, executable=sys.executable, entry=entry)
                self.assertTrue(hint, f"method={len(execution_method_prompt())}; executable={sys.executable}")
                self.assertLess(len(hint) + len(execution_method_prompt()), 1500)
                self.assertIn(entry, hint)
                self.assertIn("query verification-plan", hint)
        self.assertEqual(pc.prompt_guidance("x" * 1500, executable=sys.executable, entry="entry.py"), "")

    def test_unreadable_source_never_yields_a_current_scope_verdict(self):
        self.open()
        self.assertEqual(self.query()["status"], "checked")
        (self.root / "a.py").unlink()
        (self.root / "a.py").symlink_to(self.root / "b.py")
        result = self.query()
        self.assertEqual(result["status"], "unavailable")
        self.assertIsNone(result["suggestion"])
        result = self.record("checkpoint", {"trigger":"after_logical_change_complete", "prediction_version":1})
        self.assertFalse(result["persisted"])
        self.assertEqual(len(pc.rows(self.root, self.binding, self.budget())), 1)

    def test_disk_failure_keeps_prior_receipts(self):
        opened = self.open()
        original = pc.rows(self.root, self.binding, self.budget())
        # Inject the external durability boundary, never the prediction decision.
        with patch.object(os, "fsync", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.record("prediction", {"action": "close"})
        self.assertEqual(pc.rows(self.root, self.binding, self.budget()), original)
        self.assertEqual(self.query()["status"], "checked")
        self.assertEqual(original[0], opened)

    def test_read_only_query_does_not_create_or_remove_artifacts(self):
        self.open()
        old = self.root / ".codex-agent"
        old.mkdir()
        artifact = old / "prediction-feedback-legacy.json"
        artifact.write_text('{"send_unconfirmed":true}', encoding="utf-8")
        before = {p.relative_to(self.root).as_posix(): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        self.query()
        after = {p.relative_to(self.root).as_posix(): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        self.assertEqual(before, after)
