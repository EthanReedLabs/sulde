"""Seed-first diagnosis: valid controls, real capacity boundary, external drift."""
import hashlib
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/kb"))
import diagnostic_chain as diagnosis
import task_context as context
from engineering_contract import DEFAULT_LIMITS, EvaluationBudget
from engineering_entry import safe_evaluate
from requirement_evidence import workspace_key


class SeedBudgetTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="diagnosis-seed-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.write("src/client.py", "def request(timeout=5):\n    return timeout\n")
        self.write("src/ui.py", "from client import request\ndef show():\n    return request()\n")

    def write(self, path, text):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def noise(self, count=1100):
        for index in range(count):
            self.write(f"unrelated/entry-{index:04d}.bin", "irrelevant\n")

    def query(self, budget=None, **params):
        return safe_evaluate("query", "diagnosis", {"paths": ["src/client.py"], **params},
                             root=self.root, budget=budget)

    def located(self, result):
        self.assertIn("payload", result, result)
        view = result["payload"]
        self.assertEqual(view["status"], "located", view)
        self.assertEqual(view["workspace_key"], workspace_key(self.root))
        self.assertEqual(view["coverage"], "partial")
        self.assertFalse(view["business_authority"])
        self.assertFalse(view["persisted"])
        self.assertFalse(view["agent_behavior_verified"])
        basis = next(q for q in view["questions"] if q["kind"] == "configuration_propagation")["basis"]
        self.assertTrue(any(b["path"] == "src/client.py" for b in basis))
        for row in basis:
            self.assertEqual(row["sha256"], hashlib.sha256((self.root / row["path"]).read_bytes()).hexdigest())
        return view

    def test_normal_control_non_git_and_git(self):
        for git in (False, True):
            with self.subTest(git=git):
                if git:
                    subprocess.run(["git", "init", "-q", str(self.root)], check=True, capture_output=True)
                view = self.located(self.query())
                self.assertTrue(view["inventory_complete"])
                self.assertTrue(any(e["source"]["path"] == "src/ui.py" for e in view["relations"]))

    def test_large_non_git_keeps_explicit_source_with_original_budget(self):
        self.noise()
        budget = EvaluationBudget(time.monotonic() + .5)
        view = self.located(self.query(budget))
        self.assertFalse(view["inventory_complete"])
        self.assertEqual(view["relations"], [])
        self.assertTrue(any("discovery" in s.lower() for s in view["unknowns"]))
        self.assertIsNone(budget.reason)
        self.assertEqual(budget.limits, DEFAULT_LIMITS)
        self.assertGreater(budget.remaining["targets"], 0)
        self.assertFalse((self.root / ".git").exists())

    def test_both_inventories_share_capacity_without_exhausting_it(self):
        self.noise(550)  # Below 1,000 once, above 1,000 when scanned twice.
        budget = EvaluationBudget(time.monotonic() + .5)
        view = self.located(self.query(budget))
        self.assertFalse(view["inventory_complete"])
        self.assertIsNone(budget.reason)
        self.assertGreaterEqual(budget.remaining["targets"], 0)

    def test_two_complete_passes_at_the_shared_target_boundary(self):
        for git, noise_count, remaining in ((False, 494, 4), (True, 498, 0)):
            with self.subTest(git=git):
                self.noise(noise_count)
                if git:
                    subprocess.run(["git", "init", "-q", str(self.root)], check=True, capture_output=True)
                budget = EvaluationBudget(time.monotonic() + .5)
                view = self.located(self.query(budget))
                self.assertTrue(view["inventory_complete"])
                self.assertTrue(view["relations"])
                self.assertEqual(budget.remaining["targets"], remaining)
                self.assertIsNone(budget.reason)

    def test_large_file_set_leaves_bytes_for_revalidation(self):
        for index in range(48):
            self.write(f"src/file{index:02d}.py", "#" + "x" * 120000 + "\n")
        budget = EvaluationBudget(time.monotonic() + 2)
        view = self.located(self.query(budget))
        self.assertIsNone(budget.reason)
        self.assertGreaterEqual(budget.remaining["read_bytes"], 0)
        self.assertTrue(view["unknowns"])

    def test_optional_discovery_failure_keeps_verified_seed(self):
        with patch.object(context, "source_inventory", side_effect=PermissionError("private detail")):
            view = self.located(self.query())
        self.assertFalse(view["inventory_complete"])
        self.assertEqual(view["relations"], [])
        self.assertNotIn("private detail", str(view))

    def test_partial_discovery_does_not_hide_source_edit(self):
        self.noise()
        original = diagnosis.read_bytes
        def edited(root, path, budget, **kwargs):
            raw = original(root, path, budget, **kwargs)
            if path == "src/client.py":
                self.write(path, "def request(timeout=8):\n    return timeout\n")
            return raw
        with patch.object(diagnosis, "read_bytes", side_effect=edited):
            result = self.query()
        self.assertIn("payload", result, result)
        self.assertEqual(result["payload"]["status"], "stale")
        self.assertEqual(result["payload"]["questions"], [])

    def test_membership_drift_after_discovery_discards_relations(self):
        original = context.source_inventory
        calls = []
        def added(*args, **kwargs):
            observed = original(*args, **kwargs)
            calls.append(observed)
            if len(calls) == 1:
                self.write("new.py", "from src.client import request\nrequest()\n")
            return observed
        with patch.object(context, "source_inventory", side_effect=added):
            result = self.query()
        self.assertEqual(len(calls), 2)
        self.assertEqual(result["payload"]["status"], "stale")
        self.assertEqual(result["payload"]["relations"], [])
        self.assertEqual(result["payload"]["questions"], [])

    def test_empty_symbols_missing_and_private_paths_remain_explicit(self):
        self.assertEqual(self.query(paths=[])["payload"]["status"], "needs_location")
        self.located(self.query(paths=[], symbols=["request"]))
        self.assertEqual(self.query(paths=["absent.py"])["payload"]["sources"]["absent.py"]["availability"], "missing")
        self.write(".env", "PRIVATE=do-not-read")
        (self.root / "linked.py").symlink_to(self.root / "src/client.py")
        view = self.query(paths=[".env", "linked.py"])["payload"]
        self.assertEqual(view["sources"][".env"]["availability"], "excluded")
        self.assertEqual(view["sources"]["linked.py"]["availability"], "unreadable")
        self.assertEqual(view["questions"], [])
        self.assertNotIn("do-not-read", str(view))

    def test_hard_failures_remain_terminal(self):
        for reason in ("deadline_exhausted", "observation_cancelled", "capacity_exhausted"):
            with self.subTest(reason=reason):
                clock = [0]
                limits = {**DEFAULT_LIMITS, "output_bytes": 1} if reason == "capacity_exhausted" else DEFAULT_LIMITS
                budget = EvaluationBudget(1, clock=lambda: clock[0], limits=limits)
                original = diagnosis.read_bytes
                def stop(*args, **kwargs):
                    raw = original(*args, **kwargs)
                    if reason == "deadline_exhausted":
                        clock[0] = 2
                    elif reason == "observation_cancelled":
                        budget.cancel()
                    return raw
                with patch.object(diagnosis, "read_bytes", side_effect=stop):
                    result = self.query(budget)
                self.assertEqual(result["status"], "unavailable", result)
                self.assertEqual(result["observation_reason"], reason)
                self.assertNotIn("payload", result)
        self.located(self.query())

    def test_inventory_opt_in_leaves_other_context_defaults_unchanged(self):
        self.noise()
        bounded = EvaluationBudget(time.monotonic() + 2)
        _, complete = context.inventory(self.root, bounded, max_targets=400)
        self.assertFalse(complete)
        self.assertEqual(bounded.remaining["targets"], 600)
        self.assertIsNone(bounded.reason)
        original = EvaluationBudget(time.monotonic() + 2)
        _, complete = context.inventory(self.root, original)
        self.assertFalse(complete)
        self.assertEqual(original.reason, "capacity_exhausted")

    def test_explicit_seed_does_not_reserve_optional_git_work_ahead_of_itself(self):
        budget = EvaluationBudget(time.monotonic() + 2, limits={**DEFAULT_LIMITS, "read_bytes": 1024})
        # Core consumer only: the public entry separately budgets its own
        # implementation identity. Optional discovery cannot afford its probes.
        view = diagnosis.query(self.root, {"paths": ["src/client.py"]}, budget)
        self.located({"payload": view})
        self.assertFalse(view["inventory_complete"])
        self.assertIsNone(budget.reason)

    def test_second_inventory_limit_cannot_claim_stable_membership(self):
        original = context.source_inventory
        calls = []
        def grew(*args, **kwargs):
            observed = original(*args, **kwargs)
            calls.append(observed)
            if len(calls) == 1:
                self.noise()
            return observed
        with patch.object(context, "source_inventory", side_effect=grew):
            view = self.located(self.query())
        self.assertEqual(len(calls), 2)
        self.assertFalse(view["inventory_complete"])
        self.assertEqual(view["relations"], [])

    def test_renamed_seed_is_stale_even_when_discovery_is_partial(self):
        self.noise()
        original = context.source_inventory
        def renamed(*args, **kwargs):
            observed = original(*args, **kwargs)
            (self.root / "src/client.py").rename(self.root / "src/moved.py")
            return observed
        with patch.object(context, "source_inventory", side_effect=renamed):
            view = self.query()["payload"]
        self.assertEqual(view["status"], "stale")
        self.assertEqual(view["questions"], [])
        self.assertIn("src/client.py", view["stale_paths"])


if __name__ == "__main__":
    unittest.main()
