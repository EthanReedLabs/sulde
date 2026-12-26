"""Real source parsing with latency injected only at the source-read boundary."""
import hashlib
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/kb"))
import diagnostic_chain as diagnosis
from engineering_contract import DEFAULT_LIMITS, EvaluationBudget
from engineering_entry import safe_evaluate


class TimeBudgetTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="diagnosis-time-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.write("client.py", "def request(timeout=5):\n    return timeout\n")
        self.write("ui.py", "from client import request\ndef show():\n    return request()\n")

    def write(self, path, text):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def sources(self, count):
        for index in range(count):
            self.write(f"extra/f{index:03d}.ts", f"export function extra{index}() {{ return {index}; }}\n")

    def query(self, **params):
        return safe_evaluate("query", "diagnosis", {"paths": ["client.py"], "symbols": ["request"], **params},
                             root=self.root)

    def slow(self, *, paths=None, symbols=None, cost=.03):
        # No wall-clock sleeps or product-result patches. Real safe reads, parser,
        # inventory and publication run with one shared monotonic clock/deadline.
        clock = [time.monotonic()]
        budget = EvaluationBudget(clock[0] + .5, clock=lambda: clock[0])
        original = diagnosis.read_bytes
        first_reads = set()
        def read(root, path, shared, **options):
            raw = original(root, path, shared, **options)
            if path.startswith("extra/") and path not in first_reads:
                first_reads.add(path)
                clock[0] += cost
            return raw
        params = {"paths": ["client.py"] if paths is None else paths,
                  "symbols": ["request"] if symbols is None else symbols}
        with patch.object(diagnosis, "read_bytes", side_effect=read):
            result = safe_evaluate("query", "diagnosis", params, root=self.root, budget=budget)
        return result, budget, first_reads

    def located(self, result):
        self.assertIn("payload", result, result)
        view = result["payload"]
        self.assertEqual(view["status"], "located", view)
        self.assertEqual(view["coverage"], "partial")
        self.assertFalse(view["persisted"])
        self.assertFalse(view["business_authority"])
        self.assertFalse(view["agent_behavior_verified"])
        for question in view["questions"]:
            self.assertEqual(question["assessment"], "unverified")
            for basis in question["basis"]:
                self.assertEqual(basis["sha256"], hashlib.sha256((self.root / basis["path"]).read_bytes()).hexdigest())
        self.assertTrue(view["questions"])
        return view

    def test_normal_mixed_seed_keeps_small_candidate_chain(self):
        view = self.located(self.query())
        self.assertTrue(view["inventory_complete"])
        self.assertTrue(any(e["source"]["path"] == "ui.py" for e in view["relations"]))

    def test_partial_inventory_redundant_symbol_does_not_expand_syntax(self):
        self.sources(220)
        result, budget, extra = self.slow()
        view = self.located(result)
        self.assertFalse(view["inventory_complete"])
        self.assertEqual(view["relations"], [])
        self.assertEqual(extra, set())
        self.assertEqual(set(view["sources"]), {"client.py"})
        self.assertGreater(view["omitted_paths"], 0)
        self.assertTrue(any("incomplete" in text.lower() for text in view["unknowns"]))
        self.assertEqual(budget.limits, DEFAULT_LIMITS)
        self.assertIsNone(budget.reason)

    def test_complete_inventory_slow_expansion_leaves_revalidation_time(self):
        self.sources(30)
        result, budget, extra = self.slow()
        view = self.located(result)
        self.assertTrue(view["inventory_complete"])
        self.assertGreater(len(extra), 0)
        self.assertLess(len(extra), 30)
        self.assertGreater(view["omitted_paths"], 0)
        self.assertTrue(any("limit" in text.lower() for text in view["unknowns"]))
        self.assertIsNone(budget.reason)
        self.assertTrue(budget.publishable())

    def test_partial_inventory_unresolved_symbol_is_still_searched(self):
        self.sources(220)
        # Keep the known target inside the actually discovered subset, not among
        # the 20+ files legitimately omitted by the inventory's 200-file bound.
        self.write("aaa_future.py", "def future(timeout=8):\n    return timeout\n")
        for paths in ([], ["client.py"]):
            with self.subTest(paths=paths):
                result, budget, extra = self.slow(paths=paths, symbols=["future"])
                view = self.located(result)
                self.assertIn("aaa_future.py", view["sources"])
                self.assertGreater(len(extra), 0)
                self.assertEqual(view["relations"], [])
                self.assertFalse(view["inventory_complete"])
                basis = [b["path"] for q in view["questions"] for b in q["basis"]]
                self.assertIn("aaa_future.py", basis)
                self.assertIsNone(budget.reason)

    def test_only_some_symbols_located_still_searches_remaining_symbols(self):
        self.sources(220)
        self.write("aaa_future.py", "def future(timeout=8):\n    return timeout\n")
        result, budget, extra = self.slow(symbols=["request", "future"])
        view = self.located(result)
        basis = {b["path"] for q in view["questions"] for b in q["basis"]}
        self.assertEqual(basis, {"client.py", "aaa_future.py"})
        self.assertGreater(len(extra), 0)
        self.assertEqual(view["relations"], [])
        self.assertFalse(view["inventory_complete"])
        self.assertIsNone(budget.reason)

    def test_unresolved_symbol_absence_remains_unknown(self):
        self.sources(220)
        result, budget, extra = self.slow(paths=[], symbols=["missingSymbol"])
        self.assertIn("payload", result, result)
        view = result["payload"]
        self.assertEqual(view["status"], "needs_location")
        self.assertEqual(view["questions"], [])
        self.assertTrue(view["unknowns"])
        self.assertGreater(len(extra), 0)
        self.assertIsNone(budget.reason)

    def test_partial_mixed_seed_change_is_not_hidden_by_skipped_expansion(self):
        self.sources(220)
        original = diagnosis.context.source_inventory
        def change(*args, **options):
            result = original(*args, **options)
            self.write("client.py", "def request(timeout=8):\n    return timeout\n")
            return result
        with patch.object(diagnosis.context, "source_inventory", side_effect=change):
            view = self.query()["payload"]
        self.assertEqual(view["status"], "stale")
        self.assertEqual(view["questions"], [])
        self.assertEqual(view["relations"], [])
        self.assertIn("client.py", view["stale_paths"])

    def test_one_blocking_optional_read_still_hits_hard_deadline(self):
        self.sources(1)
        result, budget, extra = self.slow(cost=.6)
        self.assertEqual(len(extra), 1)
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["observation_reason"], "deadline_exhausted")
        self.assertNotIn("payload", result)
        self.located(self.query())

    def test_deadline_during_revalidation_is_not_published(self):
        self.sources(220)
        clock = [time.monotonic()]
        budget = EvaluationBudget(clock[0] + .5, clock=lambda: clock[0])
        original = diagnosis.read_bytes
        count = 0
        def read(root, path, shared, **options):
            nonlocal count
            raw = original(root, path, shared, **options)
            if path == "client.py":
                count += 1
                if count == 2:
                    clock[0] += .6
            return raw
        with patch.object(diagnosis, "read_bytes", side_effect=read):
            result = safe_evaluate("query", "diagnosis", {"paths": ["client.py"], "symbols": ["request"]},
                                   root=self.root, budget=budget)
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["observation_reason"], "deadline_exhausted")
        self.assertNotIn("payload", result)


if __name__ == "__main__":
    unittest.main()
