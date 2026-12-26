"""D06 normal controls then external-boundary injections; no model calls."""
import copy
import hashlib
import json
import os
from pathlib import Path
import sys
import time
import unittest
from unittest import mock

ROOT = Path(os.environ.get("SULDE_ENGINEERING_SOURCE_ROOT", str(Path(__file__).resolve().parents[1]))).resolve()
sys.path.insert(0, str(ROOT / "scripts/kb"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import execution_assistance as assistance
import engineering_entry as entry
from engineering_contract import EvaluationBudget, digest
import requirement_evidence as evidence
import test_engineering_phase2 as fixtures
import test_prediction_checkpoint as checkpoint_fixtures


def budget():
    return EvaluationBudget(time.monotonic() + 5)


class AssistanceTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.Project("test_actual_producer_reader_closeout")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root, self.binding = self.fixture.root, self.fixture.binding
        self.params = {"binding": self.binding, "definition": self.fixture.definition}

    def plan(self, **extra):
        return assistance.plan(self.root, {**self.params, **extra}, budget())

    def choice(self, request="choose", *, choice="accept", extra=None):
        params = {**self.params, **(extra or {})}
        plan = assistance.plan(self.root, params, budget())
        return assistance.record(self.root, {**params, "request_id": request, "expected_revision": plan["revision"],
            "data": {"action": "choice", "plan_id": plan["plan_id"], "choice": choice, "reason": "task_gap"}}, budget())

    def deliver(self, run="run"):
        value = self.plan()
        text = "bounded help"
        prepared = {"plan": value, "text": text, "content_sha256": hashlib.sha256(text.encode()).hexdigest()}
        return assistance.delivered(self.root, prepared, run_id=run)

    def outcome(self, original, request="outcome"):
        return assistance.record(self.root, {**self.params, "request_id": request,
            "expected_revision": len(assistance.rows(self.root, self.binding, budget())),
            "data": {"action": "outcome", "plan_id": original["payload"]["plan"]["plan_id"]}}, budget())

    def inventory(self):
        return {str(p.relative_to(self.root)): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in self.root.rglob("*") if p.is_file()}

    def test_normal_cold_start_without_model_graph_kb_or_writes(self):
        before = self.inventory()
        first = assistance.plan(self.root, {"binding": self.binding}, budget())
        self.assertEqual(first["proposal"]["mode"], "basic")
        self.assertEqual(first["context"]["observed_model"], "unknown")
        self.assertEqual(first, assistance.plan(self.root, {"binding": self.binding}, budget()))
        self.assertEqual(before, self.inventory())

    def test_normal_v3_success_and_real_failure_pair(self):
        self.assertEqual(self.fixture.produce()[0], 0)
        self.assertEqual(self.plan()["proposal"]["mode"], "basic")
        self.fixture.put("value.py", "VALUE = 3\n")
        self.fixture.definition["associations"] = []
        self.assertNotEqual(self.fixture.produce()[0], 0)
        value = self.plan()
        self.assertEqual(value["proposal"]["mode"], "targeted")
        self.assertEqual(value["facts"][0]["reason"], "engineering_gap")
        self.assertEqual(value["proposal"]["model_ability"], "not_inferred")

    def test_missing_evidence_not_missing_implementation(self):
        self.assertEqual(self.plan()["facts"][0]["reason"], "evidence_missing")

    def test_host_model_separation_and_brand_invariance(self):
        one = self.plan(context={"host": "claude-code", "requested_model": "glm", "requested_reasoning": "high"})
        two = self.plan(context={"host": "other-cli", "requested_model": "other", "requested_reasoning": "low"})
        self.assertEqual(one["proposal"], two["proposal"])
        self.assertEqual(one["context"]["observed_model"], "unknown")

    def test_environment_and_unsent_feedback_never_segment_or_label_ability(self):
        for reason in ("environment", "delivery_unobserved", "ambiguous_requirement", "unknown"):
            result = assistance.select([{"reason": reason}], repeated=True)
            self.assertEqual(result["mode"], "targeted")
            self.assertEqual(result["model_ability"], "not_inferred")

    def test_valid_alternative_keeps_strategy_no_penalty(self):
        for choice in ("keep", "decline"):
            self.choice(choice, choice=choice)
        self.assertEqual(self.plan()["proposal"]["adjustments_used"], 0)

    def test_cas_idempotency_and_corruption(self):
        value = self.plan()
        params = {**self.params, "request_id": "same", "expected_revision": 0,
                  "data": {"action": "choice", "plan_id": value["plan_id"], "choice": "accept", "reason": "gap"}}
        saved = assistance.record(self.root, params, budget())
        self.assertEqual(saved, assistance.record(self.root, params, budget()))
        with self.assertRaisesRegex(ValueError, "conflict"):
            assistance.record(self.root, {**params, "data": {**params["data"], "choice": "decline"}}, budget())
        with self.assertRaisesRegex(ValueError, "revision"):
            assistance.record(self.root, {**params, "request_id": "new"}, budget())
        path = next((self.root / assistance._store(self.root, self.binding)).glob("*.json"))
        path.write_text('{"broken":true}', encoding="utf-8")
        result = entry.safe_evaluate("query", "assistance", self.params, root=self.root)
        self.assertEqual(result["status"], "unavailable")
        self.assertFalse(result["business_authority"])

    def test_source_change_between_plan_and_choice_never_freezes_stale_plan(self):
        value = self.plan()
        self.fixture.put("SPEC.md", "changed")
        with self.assertRaisesRegex(ValueError, "stale"):
            assistance.record(self.root, {**self.params, "request_id": "old", "expected_revision": 0,
                "data": {"action": "choice", "plan_id": value["plan_id"], "choice": "accept", "reason": "gap"}}, budget())
        self.assertEqual(assistance.rows(self.root, self.binding, budget()), [])

    def test_source_change_at_publication_injection(self):
        original = assistance._append
        def changed(*args, **kwargs):
            self.fixture.put("SPEC.md", "late change")
            return original(*args, **kwargs)
        with mock.patch.object(assistance, "_append", side_effect=changed):
            with self.assertRaisesRegex(ValueError, "sources changed"):
                self.choice()
        self.assertEqual(assistance.rows(self.root, self.binding, budget()), [])

    def test_stdin_failure_not_delivered_or_adopted(self):
        value = self.plan()
        text = "bounded help"
        prepared = {"plan": value, "text": text, "content_sha256": hashlib.sha256(text.encode()).hexdigest()}
        failed = assistance.delivered(self.root, prepared, run_id="attempt", send_failed="BrokenPipeError")
        self.assertEqual(failed["payload"]["delivery"], "send_unconfirmed")
        self.assertEqual(self.plan()["proposal"]["adjustments_used"], 0)
        self.assertEqual(failed, assistance.delivered(self.root, prepared, run_id="attempt", send_failed="BrokenPipeError"))
        good = self.deliver("new-attempt")
        self.assertEqual(good["payload"]["delivery"], "observed_stdin")
        self.assertEqual(good["payload"]["behavior"], "not_inferred")

    def test_repeated_query_and_replayed_failure_do_not_escalate(self):
        self.fixture.put("value.py", "VALUE = 3\n")
        self.fixture.produce()
        self.deliver()
        first = self.plan()
        for _ in range(4):
            self.assertEqual(first, self.plan())
        self.assertEqual(first["proposal"]["mode"], "targeted")
        self.fixture.definition["associations"] = []
        self.fixture.produce()
        self.assertEqual(self.plan()["proposal"]["mode"], "segmented")
        self.choice("segment")
        changed = {**self.binding, "caller_instance": "new-attempt", "task_version": "2"}
        self.assertEqual(assistance.query(self.root, {"binding": changed, "mode": "show"}, budget())["adjustments_used"], 2)
        self.assertTrue(self.plan()["proposal"]["adjustment_capped"])

    def test_unobserved_caller_delivery_does_not_count_as_runtime_delivery(self):
        selected = self.choice()
        p = selected["payload"]["plan"]
        result = assistance.record(self.root, {**self.params, "request_id": "claim", "expected_revision": 1,
            "data": {"action": "delivery", "plan_id": p["plan_id"], "run_sha256": digest("run")}}, budget())
        self.assertEqual(result["payload"]["delivery"], "caller_reported")

    def test_self_verified_private_paths_and_extra_fields_not_accepted(self):
        self.choice()
        for data in ({"action": "outcome", "plan_id": digest("p"), "verified": True},
                     {"action": "delivery", "plan_id": digest("p"), "delivery": "observed_stdin"}):
            with self.assertRaises(ValueError):
                assistance.record(self.root, {**self.params, "request_id": "fake", "expected_revision": 1, "data": data}, budget())
        with self.assertRaises(ValueError):
            self.plan(context={"host": '/Us' 'ers/private'})
        with self.assertRaises(ValueError):
            self.plan(context={"api_key": "secret"})

    def test_outcome_actual_evidence_not_self_claim_and_late_outcome_keeps_plan(self):
        old = self.choice()
        next_plan = self.choice("new", choice="keep", extra={"diagnostic": "environment"})
        result = self.outcome(old)
        self.assertEqual(result["payload"]["result"], "unverified")
        shown = assistance.query(self.root, {**self.params, "mode": "show"}, budget())
        self.assertEqual(shown["latest"]["sha256"], next_plan["sha256"])
        self.fixture.produce()
        result = self.outcome(old, "independent")
        self.assertEqual(result["payload"]["result"], "supported")
        self.assertEqual(result["payload"]["benefit"], "not_inferred")
        self.assertEqual(result["payload"]["cost"], {"state": "unknown"})

    def test_two_distinct_verified_units_not_two_replays_reduce_one_aid(self):
        chosen = self.deliver()
        self.fixture.produce()
        self.outcome(chosen, "one")
        self.outcome(chosen, "replayed")
        self.assertEqual(self.plan()["proposal"]["mode"], "targeted")
        self.fixture.produce()
        self.outcome(chosen, "same-unit-new-run")
        self.assertEqual(self.plan()["proposal"]["mode"], "targeted")
        # A second requirement must be independently mapped, not a reworded R1.
        other = copy.deepcopy(self.fixture.definition["requirements"][0])
        other["id"] = "R2"
        self.fixture.definition["requirements"].append(other)
        # A separate observed assertion is needed; aliasing R1 is not a second unit.
        self.fixture.put("test_value.py", "import unittest\nfrom value import VALUE\nclass Value(unittest.TestCase):\n def test_value(self): self.assertEqual(VALUE, 2)\n def test_consumer(self): self.assertEqual(VALUE + 1, 3)\n")
        self.fixture.definition["associations"] = []
        self.fixture.produce()
        link = copy.deepcopy(self.fixture.definition["associations"][-1])
        link["requirement_id"] = "R2"
        link["case_id"] = "test_value.Value.test_consumer"
        link["assertion"]["expected_sha256"] = digest(3)
        self.fixture.definition["associations"].append(link)
        self.outcome(chosen, "two")
        self.assertEqual(self.plan()["proposal"]["mode"], "basic")

    def test_old_success_before_delivery_is_saved_but_not_used_for_reduction(self):
        self.fixture.put("test_value.py", "import unittest\nfrom value import VALUE\nclass Value(unittest.TestCase):\n def test_value(self): self.assertEqual(VALUE, 2)\n def test_consumer(self): self.assertEqual(VALUE + 1, 3)\n")
        other = copy.deepcopy(self.fixture.definition["requirements"][0])
        other["id"] = "R2"
        self.fixture.definition["requirements"].append(other)
        self.fixture.produce()
        link = copy.deepcopy(self.fixture.definition["associations"][0])
        link.update(requirement_id="R2", case_id="test_value.Value.test_consumer", assertion={"method": "assertEqual", "expected_sha256": digest(3)})
        self.fixture.definition["associations"].append(link)
        value = self.plan(diagnostic="environment")
        text = "bounded help"
        saved = assistance.delivered(self.root, {"plan": value, "text": text, "content_sha256": hashlib.sha256(text.encode()).hexdigest()}, run_id="late-help")
        self.assertEqual(self.outcome(saved)["payload"]["result"], "supported")
        self.assertEqual(self.plan()["proposal"]["mode"], "targeted")

    def test_history_single_file_limit_before_reading_bytes(self):
        self.fixture.put("oversized.json", "x" * 65537)
        limited = budget()
        before = limited.remaining["read_bytes"]
        result = assistance._historical(self.root, self.binding, [{"path": "oversized.json", "sha256": "0" * 64}], limited, time.time())
        self.assertEqual(result["coverage"], "partial")
        self.assertEqual(before, limited.remaining["read_bytes"])

    def test_old_delivered_plan_outcome_cannot_reduce_new_effective_choice(self):
        value = assistance.plan(self.root, {"binding": self.binding}, budget())
        text = "basic help"
        previous = assistance.delivered(self.root, {"plan": value, "text": text,
            "content_sha256": hashlib.sha256(text.encode()).hexdigest()}, run_id="previous")
        self.assertEqual(value["proposal"]["mode"], "basic")
        self.fixture.put("test_value.py", "import unittest\nfrom value import VALUE\nclass Value(unittest.TestCase):\n def test_value(self): self.assertEqual(VALUE, 2)\n def test_consumer(self): self.assertEqual(VALUE + 1, 3)\n")
        other = copy.deepcopy(self.fixture.definition["requirements"][0])
        other["id"] = "R2"
        self.fixture.definition["requirements"].append(other)
        self.fixture.produce()
        link = copy.deepcopy(self.fixture.definition["associations"][0])
        link.update(requirement_id="R2", case_id="test_value.Value.test_consumer", assertion={"method": "assertEqual", "expected_sha256": digest(3)})
        self.fixture.definition["associations"].append(link)
        selected = self.choice("new-plan", extra={"diagnostic": "environment"})
        self.assertEqual(selected["payload"]["plan"]["proposal"]["mode"], "targeted")
        self.assertEqual(self.outcome(previous)["payload"]["result"], "supported")
        self.assertEqual(self.plan()["proposal"]["mode"], "targeted")

    def test_recommendation_expiry_strategy_and_context_do_not_reset_budget(self):
        self.fixture.put("value.py", "VALUE = 3\n")
        self.fixture.produce()
        saved = self.deliver()
        self.fixture.definition["associations"] = []
        self.fixture.produce()
        self.assertEqual(self.plan()["proposal"]["mode"], "segmented")
        changed = self.plan(context={"requested_reasoning": "different"})
        self.assertEqual(changed["proposal"]["mode"], "targeted")
        self.assertEqual(changed["proposal"]["adjustments_used"], 1)
        with mock.patch.object(assistance.time, "time", return_value=saved["at"] + 31 * 86400):
            value = self.plan()
        self.assertEqual(value["proposal"]["mode"], "targeted")
        self.assertEqual(value["proposal"]["adjustments_used"], 1)
        # A valid historical row written by a different strategy version.
        row = copy.deepcopy(saved)
        row["payload"]["plan"]["strategy"]["version"] = 0
        row["sha256"] = digest({k: v for k, v in row.items() if k != "sha256"})
        path = next((self.root / assistance._store(self.root, self.binding)).glob("*.json"))
        path.write_text(json.dumps(row), encoding="utf-8")
        self.assertEqual(self.plan()["proposal"]["mode"], "targeted")
        self.assertEqual(self.plan()["proposal"]["adjustments_used"], 1)

    def test_d04_sources_and_prediction_version_rechecked_before_choice_publication(self):
        for mutation in ("member", "content", "prediction"):
            with self.subTest(mutation=mutation):
                fixture = checkpoint_fixtures.CheckpointTests("test_new_member_during_checkpoint_is_not_persisted_as_current")
                fixture.setUp()
                self.addCleanup(fixture.doCleanups)
                fixture.open()
                (fixture.root / "a.py").write_text("VALUE = 2\n", encoding="utf-8")
                params = {"binding": fixture.binding, "checkpoint": {"prediction_version": 1, "trigger": "after_logical_change_complete"}}
                value = assistance.plan(fixture.root, params, budget())
                original = assistance._append
                def changed(*args, **kwargs):
                    if mutation == "prediction":
                        fixture.record("prediction", {"action": "close"})
                    else:
                        (fixture.root / ("outside.py" if mutation == "member" else "a.py")).write_text("NEW=3\n", encoding="utf-8")
                    return original(*args, **kwargs)
                with mock.patch.object(assistance, "_append", side_effect=changed):
                    with self.assertRaisesRegex(ValueError, "checkpoint|sources changed"):
                        assistance.record(fixture.root, {**params, "request_id": "choose", "expected_revision": 0,
                            "data": {"action": "choice", "plan_id": value["plan_id"], "choice": "accept", "reason": "checked"}}, budget())
                self.assertEqual(assistance.rows(fixture.root, fixture.binding, budget()), [])

    def test_d04_normal_choice_and_lock_boundary_revalidation(self):
        import prediction_checkpoint as pc
        fixture = checkpoint_fixtures.CheckpointTests("test_due_nodes_and_same_path_new_contents")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.open()
        params = {"binding": fixture.binding, "checkpoint": {"prediction_version": 1, "trigger": "after_logical_change_complete"}}
        value = assistance.plan(fixture.root, params, budget())
        record = {**params, "request_id": "normal", "expected_revision": 0,
                  "data": {"action": "choice", "plan_id": value["plan_id"], "choice": "accept", "reason": "gap"}}
        locked = {"value": False}
        original_lock, original_unlock, original_git = assistance.lock_exclusive_nonblocking, assistance.unlock, pc.git_read
        def acquire(handle):
            original_lock(handle)
            locked["value"] = True
        def release(handle):
            locked["value"] = False
            original_unlock(handle)
        def git(*args, **kwargs):
            self.assertFalse(locked["value"], "no subprocess work under the assistance lock")
            return original_git(*args, **kwargs)
        with mock.patch.object(assistance, "lock_exclusive_nonblocking", side_effect=acquire), \
                mock.patch.object(assistance, "unlock", side_effect=release), mock.patch.object(pc, "git_read", side_effect=git):
            saved = assistance.record(fixture.root, record, budget())
        self.assertEqual(saved["payload"]["plan"]["checkpoint_inputs"]["observation"]["suggestion"], "due_gap")
        value = assistance.plan(fixture.root, params, budget())
        def late_change(handle):
            original_lock(handle)
            (fixture.root / "a.py").write_text("VALUE = 3\n", encoding="utf-8")
        with mock.patch.object(assistance, "lock_exclusive_nonblocking", side_effect=late_change):
            with self.assertRaisesRegex(ValueError, "checkpoint sources changed"):
                assistance.record(fixture.root, {**record, "request_id": "late", "expected_revision": 1,
                    "data": {**record["data"], "plan_id": value["plan_id"]}}, budget())
        self.assertEqual(len(assistance.rows(fixture.root, fixture.binding, budget())), 1)

    def test_incompatible_history_falls_back_without_new_budget(self):
        self.fixture.put("value.py", "VALUE = 3\n")
        self.fixture.produce()
        self.deliver()
        self.fixture.definition["associations"] = []
        self.fixture.produce()
        self.choice("segment")
        other = {"context": {"host_version": "different"}}
        proposal = self.plan(**other)["proposal"]
        self.assertEqual(proposal["mode"], "basic")
        self.assertEqual(proposal["adjustments_used"], 2)
        self.assertTrue(proposal["inapplicable_history_fallback"])
        self.assertIn("engineering_gap", proposal["reasons"])
        self.choice("fallback", extra=other)
        self.assertEqual(self.plan(**other)["proposal"]["adjustments_used"], 2)
        self.assertEqual(len(assistance.rows(self.root, self.binding, budget())), 3)

    def test_old_unseen_failure_is_not_a_post_delivery_recurrence(self):
        self.fixture.put("value.py", "VALUE = 3\n")
        self.fixture.produce()
        first = copy.deepcopy(self.fixture.definition["associations"])
        self.fixture.definition["associations"] = []
        self.fixture.produce()
        old_unseen = copy.deepcopy(self.fixture.definition["associations"])
        self.fixture.definition["associations"] = first
        self.deliver()
        self.fixture.definition["associations"] = old_unseen
        self.assertEqual(self.plan()["proposal"]["mode"], "targeted")

    def test_expired_cross_project_history_and_unknown_identity_never_promote(self):
        saved = self.choice()
        path = assistance._store(self.root, self.binding) + f"/{saved['revision']:08d}-{digest(saved['request_id'])}.json"
        ref = {"path": path, "sha256": hashlib.sha256((self.root / path).read_bytes()).hexdigest()}
        value = self.plan(history_refs=[ref, ref])
        self.assertEqual(len(value["history"]["sample_sha256"]), 1)
        self.assertEqual(value["history"]["promotion"], "insufficient_evidence")
        with mock.patch.object(assistance.time, "time", return_value=saved["at"] + 31 * 86400):
            value = self.plan(history_refs=[ref])
        self.assertEqual(value["history"]["coverage"], "partial")
        self.assertEqual(value["history"]["sample_sha256"], [])
        changed = {**self.binding, "project_key": "other"}
        other = assistance.plan(self.root, {"binding": changed, "history_refs": [ref]}, budget())
        self.assertEqual(other["history"]["sample_sha256"], [])

    def test_handoff_budget_survives_new_task_but_no_authority_or_start(self):
        self.choice()
        target = {"task_id": "next", "slug": "next", "output": ".codex-agent/next.last.md", "request_id": "next"}
        result = entry.evaluate("record", "prepare-handoff", {**self.params, "assistance": True,
            "successor": target, "request_id": "handoff", "expected_revision": 0}, root=self.root)
        row = result["payload"]
        self.assertFalse(row["payload"]["execution_started"])
        self.assertFalse(row["payload"]["authority_transferred"])
        path = evidence._store(self.root, self.binding) + f"/{row['revision']:08d}-{digest(row['request_id'])}.json"
        binding = {**self.binding, "task_id": "next"}
        params = {"binding": binding, "handoff": path}
        value = assistance.plan(self.root, params, budget())
        self.assertEqual(value["proposal"]["adjustments_used"], 1)
        value = assistance.record(self.root, {**params, "request_id": "next-choice", "expected_revision": 0,
            "data": {"action": "choice", "plan_id": value["plan_id"], "choice": "keep", "reason": "continuation"}}, budget())
        self.assertEqual(assistance.plan(self.root, {"binding": binding}, budget())["proposal"]["adjustments_used"], 1)

    def test_expired_budget_readonly_and_missing_optional_mapping(self):
        before = self.inventory()
        self.assertIsNone(assistance.managed_input(self.root, None, task_id="task"))
        with self.assertRaises(ValueError):
            assistance.plan(self.root, self.params, EvaluationBudget(time.monotonic() - 1))
        self.assertEqual(before, self.inventory())


if __name__ == "__main__":
    unittest.main()
