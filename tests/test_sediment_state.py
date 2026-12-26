"""Qualification retries/budgets with no real provider calls."""
from __future__ import annotations

from contextlib import closing
import hashlib
import os
from pathlib import Path
import runpy
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

from tests import test_storage_migrate as fixtures


runtime = SimpleNamespace(**runpy.run_path(str(fixtures.ROOT / "scripts/kb/sediment_state.py")))


def sha(text):
    return hashlib.sha256(str(text).encode()).hexdigest()


class QualificationStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(self.home)})
        self.env.start()
        self.addCleanup(self.env.stop)
        old = os.environ.pop("SULDE_STORAGE_CONFIG", None)
        self.addCleanup(lambda: os.environ.update({"SULDE_STORAGE_CONFIG": old}) if old is not None else None)
        with closing(sqlite3.connect(self.home / "memory.db")) as c:
            c.execute("CREATE TABLE mem_entries(id INTEGER PRIMARY KEY)")
        self.state = runtime.State(self.home)

    def reserve(self, candidate="c", source="s", **options):
        return self.state.reserve_call(sha(candidate), sha(source), wake_id=options.pop("wake_id", "wake"), **options)

    def test_read_paths_do_not_create_schema_and_qualified_cache_is_consumable(self):
        before = (self.home / "memory.db").read_bytes()
        self.assertTrue(self.state.due(sha("c"), sha("s"), now=100)["due"])
        self.assertEqual((self.home / "memory.db").read_bytes(), before)
        reserved = self.reserve(now=100)
        result = {"decision": {"text": "preserved"}, "qualification": {"status": "qualified"}}
        self.state.finish(reserved, "qualified", result=result, now=101)
        cached = self.state.due(sha("c"), sha("s"), now=102)
        self.assertFalse(cached["due"])
        self.assertEqual(cached["result"], result)

    def test_no_memory_database_discovery_is_readonly_and_first_reserve_initializes_same_domain(self):
        (self.home / "memory.db").unlink()
        self.assertTrue(self.state.due(sha("c"), sha("s"), now=100)["due"])
        self.assertFalse((self.home / "memory.db").exists())
        reserved = self.reserve(now=100)
        self.assertTrue(reserved["reserved"])
        with closing(self.state.store.connect(readonly=True)) as c:
            self.assertIsNotNone(c.execute("SELECT name FROM sqlite_master WHERE name='mem_entries'").fetchone())
        self.assertEqual([path.name for path in self.home.glob("*.db")], ["memory.db"])

    def test_unchanged_waiting_results_do_not_repeat_but_source_change_preserves_old(self):
        for index, status in enumerate(("needs_evidence", "needs_context", "semantic_conflict", "privacy_review", "project_only", "low_increment")):
            candidate = sha(index)
            self.state.record(candidate, sha("old-source"), status, result={"status": status}, now=100)
            self.assertFalse(self.state.due(candidate, sha("old-source"), now=100000)["due"])
            self.assertTrue(self.state.due(candidate, sha("new-source"), now=100000)["due"])
            self.assertEqual(self.state.due(candidate, sha("old-source"), now=100000)["status"], status)

    def test_failure_backoff_is_five_then_thirty_minutes_and_maximum_three_calls(self):
        first = self.reserve(now=100)
        self.state.finish(first, "processing_failed", result={"failure_kind": "invalid_output"}, now=101)
        self.assertFalse(self.reserve(now=400)["reserved"])
        second = self.reserve(now=401)
        self.assertEqual(second["attempt"], 2)
        self.state.finish(second, "processing_failed", result={"failure_kind": "provider_timeout"}, now=402)
        self.assertFalse(self.reserve(now=2201)["reserved"])
        third = self.reserve(now=2202)
        self.assertEqual(third["attempt"], 3)
        self.state.finish(third, "processing_failed", now=2203)
        self.assertEqual(self.reserve(now=100000)["reason"], "attempt_limit")

    def test_unknown_expired_call_consumes_budget_and_stale_finish_cannot_replace_retry(self):
        old = self.reserve(now=100, lease_seconds=2)
        self.assertFalse(self.reserve(now=103)["reserved"])
        current = self.reserve(now=402)
        self.assertEqual(current["wake_calls"], 2)
        with self.assertRaises(runtime.StateError):
            self.state.finish(old, "qualified", now=403)
        self.state.finish(current, "needs_evidence", now=403)
        with closing(self.state.store.connect(readonly=True)) as c:
            row = c.execute("SELECT detail_json FROM qualification_budget WHERE budget_key=?", ("call:" + old["token"],)).fetchone()
            self.assertIn("started_unknown", row["detail_json"])

    def test_host_denied_and_provider_budget_exhausted_do_not_automatically_retry(self):
        for index, kind in enumerate(("host_denied", "budget_exhausted")):
            call = self.reserve(candidate=index, now=100)
            self.state.finish(call, "processing_failed", result={"qualification": {"failure_kind": kind}}, now=101)
            response = self.state.due(sha(index), sha("s"), now=100000)
            self.assertEqual(response["status"], kind)
            self.assertFalse(response["due"])

    def test_five_per_wake_twenty_per_day_are_persisted_before_provider_start(self):
        calls = []
        for wake in range(4):
            for index in range(5):
                call = self.reserve(candidate=f"{wake}:{index}", wake_id=f"wake-{wake}", now=100)
                self.assertTrue(call["reserved"])
                calls.append(call)
            denied = self.reserve(candidate=f"{wake}:sixth", wake_id=f"wake-{wake}", now=100)
            self.assertEqual(denied["reason"], "wake_budget_exhausted")
        self.assertEqual(self.reserve(candidate="new", wake_id="new-wake", now=100)["reason"], "day_budget_exhausted")
        self.assertTrue(self.reserve(candidate="new", wake_id="new-wake", now=86401)["reserved"])
        # None of the 20 calls was finished; unknown outcomes still cost budget.
        with closing(self.state.store.connect(readonly=True)) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM qualification_budget WHERE budget_key LIKE 'call:%'").fetchone()[0], 21)

    def test_parallel_reservation_is_one_owner_and_one_call(self):
        self.state.ensure()
        barrier = threading.Barrier(3)
        outcomes, errors = [], []
        def worker():
            try:
                local = runtime.State(self.home)
                barrier.wait(timeout=5)
                outcomes.append(local.reserve_call(sha("c"), sha("s"), wake_id="wake", now=100))
            except Exception as error:
                errors.append(type(error).__name__)
        workers = [threading.Thread(target=worker) for _ in range(3)]
        for thread in workers:
            thread.start()
        for thread in workers:
            thread.join(timeout=10)
        self.assertFalse(errors)
        self.assertTrue(all(not thread.is_alive() for thread in workers))
        self.assertEqual(sum(result["reserved"] for result in outcomes), 1)

    def test_budget_storage_failure_rolls_back_reservation_without_a_provider_call(self):
        self.state.ensure()
        with self.state.store.write() as c:
            c.execute("CREATE TRIGGER injected_budget_failure BEFORE INSERT ON qualification_budget BEGIN SELECT RAISE(ABORT,'fixture'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.reserve(now=100)
        self.assertTrue(self.state.due(sha("c"), sha("s"), now=101)["due"])
        with self.state.store.write() as c:
            c.execute("DROP TRIGGER injected_budget_failure")
        self.assertEqual(self.reserve(now=101)["wake_calls"], 1)

    def test_finish_response_loss_is_idempotent_and_cannot_change_the_result(self):
        reserved = self.reserve(now=100)
        self.state.finish(reserved, "needs_evidence", result={"missing": "report"}, now=101)
        duplicate = self.state.finish(reserved, "needs_evidence", result={"missing": "report"}, now=102)
        self.assertTrue(duplicate["already_finished"])
        with self.assertRaises(runtime.StateError):
            self.state.finish(reserved, "qualified", result={"missing": "report"}, now=103)

    def test_rule_generator_and_candidate_content_are_independent_identities(self):
        self.state.record(sha("c"), sha("s"), "needs_context", now=100)
        for options in ({"rule_version": "rule-2"}, {"generator_version": "generator-2"}):
            self.assertTrue(self.state.due(sha("c"), sha("s"), now=100, **options)["due"])
        self.assertTrue(self.state.due(sha("changed-c"), sha("s"), now=100)["due"])

    def test_corrupt_identity_or_negative_budget_does_not_launch_or_reuse_a_result(self):
        key = self.state.record(sha("c"), sha("s"), "needs_context", now=100)["key"]
        with self.state.store.write() as c:
            c.execute("UPDATE qualifications SET source_sha256=? WHERE qualification_key=?", (sha("other-source"), key))
        with self.assertRaises(runtime.StateError):
            self.state.due(sha("c"), sha("s"), now=101)
        with self.state.store.write() as c:
            c.execute("INSERT INTO qualification_budget VALUES ('day:19700101',-1,'{}',100)")
        with self.assertRaises(runtime.StateError):
            self.reserve(candidate="new", now=101)

    def test_publication_pointer_is_exact_bound_idempotent_and_not_success_authority(self):
        call = self.reserve(now=100)
        result = {"decision": {"action": "new"}, "qualification": {"qualification_sha256": sha("qualified")}}
        self.state.finish(call, "qualified", result=result, now=101)
        options = {"op_key": "verified-op", "qualification_sha256": sha("qualified"), "now": 102}
        first = self.state.note_publication(sha("c"), sha("s"), **options)
        self.assertFalse(first["publication_verified"])
        self.assertTrue(self.state.note_publication(sha("c"), sha("s"), **options)["already_noted"])
        cached = self.state.due(sha("c"), sha("s"), now=103)
        self.assertEqual(cached["result"]["publication"], {"op_key": "verified-op"})
        self.assertTrue(self.state.finish(call, "qualified", result=result, now=103)["already_finished"])
        with self.assertRaises(runtime.StateError):
            self.state.note_publication(sha("c"), sha("s"), **{**options, "op_key": "different-op"})
        with self.assertRaises(runtime.StateError):
            self.state.note_publication(sha("c"), sha("changed-source"), **options)
        with self.assertRaises(runtime.StateError):
            self.state.note_publication(sha("c"), sha("s"), **{**options, "qualification_sha256": sha("wrong")})

    def test_waiting_or_provider_result_cannot_mint_a_publication_pointer(self):
        call = self.reserve(now=100)
        with self.assertRaises(runtime.StateError):
            self.state.finish(call, "qualified", result={"publication": {"op_key": "invented"}}, now=101)
        self.state.finish(call, "needs_evidence", result={"qualification": {"qualification_sha256": sha("q")}}, now=101)
        with self.assertRaises(runtime.StateError):
            self.state.note_publication(sha("c"), sha("s"), op_key="op", qualification_sha256=sha("q"), now=102)


@unittest.skipUnless(os.environ.get("SULDE_TEST_PG_CONFIG"), "explicit isolated PostgreSQL fixture required")
class PostgresQualificationTests(unittest.TestCase):
    setUp = fixtures.RealMigrationTests.setUp
    new_target = fixtures.RealMigrationTests.new_target
    snapshot = fixtures.RealMigrationTests.snapshot

    def test_pg_lease_budget_cas_retries_and_unchanged_results(self):
        state = runtime.State(self.target.home, target=self.target)
        self.assertTrue(state.due(sha("c"), sha("s"), now=100)["due"])
        state.ensure()
        barrier = threading.Barrier(2)
        results, errors = [], []
        def worker():
            try:
                local = runtime.State(self.target.home, target=self.target)
                barrier.wait(timeout=5)
                results.append(local.reserve_call(sha("c"), sha("s"), wake_id="wake", now=100))
            except Exception as error:
                errors.append(type(error).__name__)
        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertFalse(errors)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(sum(result["reserved"] for result in results), 1)
        call = next(result for result in results if result["reserved"])
        state.finish(call, "processing_failed", now=101)
        self.assertFalse(state.due(sha("c"), sha("s"), now=400)["due"])
        retry = state.reserve_call(sha("c"), sha("s"), wake_id="next-wake", now=401)
        state.finish(retry, "qualified", result={"decision": "persisted"}, now=402)
        self.assertEqual(state.due(sha("c"), sha("s"), now=403)["result"], {"decision": "persisted"})


if __name__ == "__main__":
    unittest.main()
