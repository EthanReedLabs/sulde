"""Caller limits must not become a shared source failure."""
from collections import Counter
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests import test_engineering_phase2 as fixture
from tests import test_d07_case_pages as pages
from tests import test_goal_feedback as goals

evidence, budget = fixture.evidence, fixture.budget


class ReadLimitTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.raw = b"valid evidence bytes"
        (self.root / "source.txt").write_bytes(self.raw)

    def test_success_reused_with_each_callers_limit(self):
        with mock.patch.object(evidence, "_read_bytes", wraps=evidence._read_bytes) as reads:
            with evidence.FrozenReadSet(budget()) as shared:
                first = evidence.read_bytes(self.root, "source.txt", shared.budget, max_bytes=len(self.raw))
                with self.assertRaisesRegex(ValueError, "source exceeds per-file limit"):
                    evidence.read_bytes(self.root, "source.txt", shared.budget, max_bytes=4)
                again = evidence.read_bytes(self.root, "source.txt", shared.budget)
                count = reads.call_count
                observed = shared.finish()
        self.assertEqual(first, self.raw)
        self.assertIs(first, again)
        self.assertEqual(count, 1)
        self.assertEqual(observed["status"], "revalidated")

    def test_small_limit_does_not_poison_later_readers(self):
        for allowed in (len(self.raw), None):
            with self.subTest(allowed=allowed), evidence.FrozenReadSet(budget()) as shared:
                with self.assertRaisesRegex(ValueError, "source exceeds per-file limit"):
                    evidence.read_bytes(self.root, "source.txt", shared.budget, max_bytes=4)
                self.assertEqual(shared.budget.remaining["read_bytes"], shared.budget.limits["read_bytes"])
                found = evidence.read_bytes(self.root, "source.txt", shared.budget, max_bytes=allowed)
                self.assertEqual(found, self.raw)
                self.assertIs(evidence.read_bytes(self.root, "source.txt", shared.budget), found)
                self.assertEqual(shared.finish()["status"], "revalidated")

    def test_limit_failure_closes_descriptors_and_keeps_error_contract(self):
        target = evidence.os
        if evidence.os.name == "nt":
            from windows_source_io import Directory
            target = Directory
        opening, closing = target.open, evidence.os.close
        opened, closed = [], []

        def tracked_open(*args, **kwargs):
            fd = opening(*args, **kwargs)
            opened.append(fd)
            return fd

        def tracked_close(fd):
            closing(fd)
            closed.append(fd)

        with mock.patch.object(target, "open", autospec=True, side_effect=tracked_open), \
             mock.patch.object(evidence.os, "close", side_effect=tracked_close):
            with evidence.FrozenReadSet(budget()) as shared:
                with self.assertRaises(ValueError) as caught:
                    evidence.read_bytes(self.root, "source.txt", shared.budget, max_bytes=4)
        self.assertIs(type(caught.exception), ValueError)
        self.assertEqual(str(caught.exception), "source exceeds per-file limit")
        self.assertTrue(opened)
        self.assertEqual(Counter(opened), Counter(closed))
        self.assertIsNone(evidence.active_read_set(shared.budget))

    def test_missing_file_observation_revalidated_after_creation(self):
        with evidence.FrozenReadSet(budget()) as shared:
            with shared.domain("missing"):
                with self.assertRaises(FileNotFoundError):
                    evidence.read_bytes(self.root, "new.txt", shared.budget)
            (self.root / "new.txt").write_bytes(self.raw)
            observed = shared.finish()
        self.assertEqual(observed["changed_domains"], ["missing"])
        self.assertEqual(evidence.read_bytes(self.root, "new.txt", budget()), self.raw)

    def test_cancelled_scope_cannot_reuse_and_does_not_leak(self):
        with evidence.FrozenReadSet(budget()) as shared:
            self.assertEqual(evidence.read_bytes(self.root, "source.txt", shared.budget), self.raw)
            shared.budget.cancel()
            with self.assertRaisesRegex(ValueError, "budget exhausted"):
                evidence.read_bytes(self.root, "source.txt", shared.budget)
        self.assertIsNone(evidence.active_read_set(shared.budget))
        (self.root / "source.txt").write_bytes(b"new contents")
        self.assertEqual(evidence.read_bytes(self.root, "source.txt", budget()), b"new contents")


class ConsumerTests(goals.GoalFixture):
    prepare_large_cases = pages.CasePageDeliveryTests.prepare_large_cases
    large_cases = pages.CasePageDeliveryTests.large_cases
    target_page = pages.CasePageDeliveryTests.target_page
    rewrite_index = pages.CasePageDeliveryTests.rewrite_index

    def test_bad_page_limit_does_not_taint_goal_source_in_query_or_cli(self):
        rc, row = self.large_cases()
        self.assertEqual(rc, 0)
        _, index, page = self.target_page(row)
        self.define_goal(produce=False)
        self.record({**self.review(), "evidence": [self.ref(page.relative_to(self.root).as_posix())]}, "review")
        params = {"binding": self.binding, "definition": self.definition,
                  "paths": ["value.py"], "consumers": {"value.py": ["test_value"]}}

        def query():
            return fixture.entry.evaluate("query", "verification-plan", params,
                                          root=self.root, budget=budget())["payload"]

        normal = query()["assembly"]["requirements"]
        self.assertEqual(normal["requirements"][0]["assessment"], "supported")
        self.assertEqual(normal["goal_alignment"]["status"], "agent_assessed")
        # Corrupt only the selected page's declared size, leaving its actual
        # bytes and the goal review's independent source reference unchanged.
        selected = next(p for p in index["case_pages"]["pages"] if p["path"].endswith(page.name))
        selected["bytes"] = 1
        self.rewrite_index(row, index)
        before = {p.relative_to(self.root).as_posix(): p.read_bytes()
                  for p in self.root.rglob("*") if p.is_file()}
        direct = query()
        cli = subprocess.run([sys.executable, "-B", str(fixture.ROOT / "scripts/kb/engineering_entry.py"),
            "query", "verification-plan", "--root", str(self.root), "--input-json", json.dumps(params)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertEqual(cli.returncode, 0, cli.stdout + cli.stderr)
        for result in (direct, json.loads(cli.stdout)["payload"]):
            facts = result["assembly"]["requirements"]
            clause = facts["requirements"][0]
            self.assertEqual(clause["assessment"], "unverified")
            self.assertEqual(clause["observations"][0]["reason"], "unreadable_or_invalid_source")
            self.assertEqual(facts["goal_alignment"]["status"], "agent_assessed")
            self.assertTrue(facts["goal_alignment"]["goals"][0]["source_current"])
            self.assertFalse(result["business_authority"])
            self.assertFalse(result["execution_started"])
        self.assertEqual(before, {p.relative_to(self.root).as_posix(): p.read_bytes()
                                for p in self.root.rglob("*") if p.is_file()})


if __name__ == "__main__":
    unittest.main()
