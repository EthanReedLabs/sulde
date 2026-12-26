"""Metadata registration and read-only stage/graph diagnostics, without models."""
from __future__ import annotations

from contextlib import closing
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import unittest
from unittest import mock

from tests.test_distill_coverage import ROOT, EMPTY, load, state
from tests import test_distill_status as fixtures

recovery = load("distill_recovery_tests", "scripts/kb/distill-recovery.py")
review = load("distill_review_tests", "scripts/kb/distill_review.py")


class RecoveryTests(unittest.TestCase):
    # Reuse the real producer-schema fixture and its zero-write status assertions.
    setUp = fixtures.DistillStatusTests.setUp
    database = fixtures.DistillStatusTests.database
    row = fixtures.DistillStatusTests.row
    snapshot = fixtures.DistillStatusTests.snapshot
    status = fixtures.DistillStatusTests.status

    def store(self):
        self.database()
        self.row(82304)
        self.row(84439)
        store = state.Store(self.home)
        store.initialize_cursor(84658)
        return store

    def runtime(self):
        return vars(state)

    def cli(self, *args):
        return subprocess.run([sys.executable, "-B", str(ROOT / "scripts/kb/distill-recovery.py"),
                               "--home", str(self.home), *map(str, args)],
                              text=True, encoding="utf-8", errors="replace", capture_output=True, timeout=20)

    def plan(self, store, **kwargs):
        return recovery.range_plan(store, self.runtime(), 82303, 84439, **kwargs)

    def test_normal_registration_changes_only_range_metadata(self):
        store = self.store()
        before = self.snapshot()
        planned = self.plan(store)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(planned["eligible_source_rows"], 2)  # sparse IDs are not row counts
        with mock.patch.object(store, "claim", side_effect=AssertionError("claim")), \
             mock.patch.object(store, "finish", side_effect=AssertionError("finish")):
            result = self.plan(store, apply=True, expected_target=planned["target_sha256"])
        self.assertEqual(result["status"], "registered")
        self.assertEqual(result["processed_by_registration"], 0)
        self.assertTrue(result["future_worker_may_process"])
        summary = store.summary()
        self.assertEqual((summary["scan_id"], summary["processed_id"]), (84658, 84658))
        self.assertEqual(summary["coverage"], {})
        self.assertEqual(summary["jobs"], {})
        with closing(store.connect(readonly=True)) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) AS n FROM mem_entries").fetchone()["n"], 2)
            self.assertEqual(c.execute("SELECT COUNT(*) AS n FROM distill_meta").fetchone()["n"], 3)
        self.assertEqual(set(self.snapshot()), set(before))

    def test_duplicate_range_never_rewinds_a_later_cursor(self):
        store = self.store()
        target = self.plan(store)["target_sha256"]
        first = self.plan(store, apply=True, expected_target=target)
        store.advance_range(first["work_key"], 83000, 84439)
        before = self.snapshot()
        again = self.plan(store, apply=True, expected_target=target)
        self.assertEqual(again["cursor"], 83000)
        self.assertEqual(self.snapshot(), before)

    def test_bad_ranges_or_targets_do_not_write(self):
        store = self.store()
        before = self.snapshot()
        for start, end in ((True, 2), (0.5, 3), (-1, 3), (4, 3), (3, 3)):
            with self.subTest(start=start, end=end), self.assertRaises(ValueError):
                recovery.range_plan(store, self.runtime(), start, end, apply=True, expected_target="wrong")
        for target in (None, "wrong"):
            with self.assertRaises(ValueError):
                self.plan(store, apply=True, expected_target=target)
        self.assertEqual(self.snapshot(), before)

    def test_core_api_rejects_noninteger_metadata(self):
        store = self.store()
        before = self.snapshot()
        for start in (True, 0.5):
            with self.assertRaises(state.StateError):
                store.register_range(start, 5)
        self.assertEqual(self.snapshot(), before)

    def test_in_transaction_validation_failure_rolls_back(self):
        store = self.store()
        before = self.snapshot()
        def broken(_):
            raise ValueError("target changed")
        with self.assertRaises(ValueError):
            store.register_range(1, 5, validate=broken)
        self.assertEqual(self.snapshot(), before)

    def test_post_commit_readback_failure_reports_unknown_not_no_effect(self):
        store = self.store()
        target = self.plan(store)["target_sha256"]
        register = store.register_range
        def register_then_lose_readback(start, end, *, validate=None):
            key = register(start, end, validate=validate)
            store.connect = mock.Mock(side_effect=OSError("readback unavailable"))
            return key
        output = io.StringIO()
        with mock.patch.object(store, "register_range", new=register_then_lose_readback), \
             mock.patch.object(recovery, "open_store", return_value=(store, self.runtime())), \
             mock.patch.object(sys, "argv", ["recovery", "--home", str(self.home), "range", "82303", "84439", "--apply", "--expect-target", target]), \
             redirect_stdout(output):
            self.assertEqual(recovery.main(), 2)
        self.assertEqual(json.loads(output.getvalue())["recovery_applied"], "unknown")
        with closing(sqlite3.connect(self.home / "memory.db")) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM distill_meta WHERE key LIKE 'backfill:%'").fetchone()[0], 1)

    def test_route_or_physical_database_change_invalidates_plan(self):
        store = self.store()
        wanted = self.plan(store)["target_sha256"]
        path = self.home / "memory.db"
        path.rename(self.home / "prior.db")
        shutil.copyfile(self.home / "prior.db", path)
        before = self.snapshot()
        with self.assertRaises(ValueError):
            self.plan(store, apply=True, expected_target=wanted)
        self.assertEqual(self.snapshot(), before)
        profile = {"schema": "sulde-storage-v1", "backend": "sqlite", "store_id": "changed"}
        (self.home / "storage.json").write_text(json.dumps(profile), encoding="utf-8")
        before = self.snapshot()
        with self.assertRaises(ValueError):
            self.plan(store, apply=True, expected_target=wanted)
        self.assertEqual(self.snapshot(), before)

    def test_real_cli_plan_apply_and_execution_flag_rejection(self):
        store = self.store()
        planned = self.cli("range", 82303, 84439)
        self.assertEqual(planned.returncode, 0, planned.stderr)
        target = json.loads(planned.stdout)["target_sha256"]
        applied = self.cli("range", 82303, 84439, "--apply", "--expect-target", target)
        self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
        before = self.snapshot()
        bad = self.cli("range", 1, 5, "--apply", "--backfill-batches", 1)
        self.assertEqual(bad.returncode, 2)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(store.summary()["jobs"], {})

    def old_runtime(self):
        # Protocol fixture for the previous public signature. Do not make the
        # test suite depend on private Git history or an installed plugin.
        root = self.home.parent / "installed-baseline"
        for relative in ("scripts/kb/distill_state.py", "tools/kb-index/storage.py"):
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            text = (ROOT / relative).read_text(encoding="utf-8")
            if relative.endswith("distill_state.py"):
                start = text.index("    def register_range(")
                end = text.index("    def preferred_lane(", start)
                text = (text[:start] + "    def register_range(self, start, end):\n"
                        '        with self.write() as c' ':\n'
                        "            return self._register_range(c, start, end)\n\n" + text[end:])
            path.write_text(text, encoding="utf-8")
        return root

    def test_older_installed_api_can_register_without_a_runtime_upgrade(self):
        self.store()
        old = self.old_runtime()
        store, runtime = recovery.open_store(old, self.home)
        self.assertNotIn("validate", recovery.inspect.signature(store.register_range).parameters)
        target = recovery.target_identity(store)
        planned = self.cli("--runtime-root", old, "range", 82303, 84439)
        self.assertEqual(planned.returncode, 0, planned.stdout + planned.stderr)
        result = recovery.range_plan(store, runtime, 82303, 84439, apply=True, expected_target=target)
        self.assertEqual(result["status"], "registered")
        self.assertEqual(store.summary()["coverage"], {})

    def test_missing_routing_module_or_partial_schema_never_falls_back(self):
        self.store()
        root = self.old_runtime()
        (root / "tools/kb-index/storage.py").unlink()
        profile = self.home / "storage.json"
        profile.write_text(json.dumps({"schema": "sulde-storage-v1", "backend": "postgres",
                                      "store_id": "fixture", "dsn": "postgresql://127.0.0.1:1/fixture"}), encoding="utf-8")
        profile.chmod(0o600)
        before = self.snapshot()
        failed = self.cli("--runtime-root", root, "range", 1, 10, "--apply", "--expect-target", "wrong")
        self.assertEqual(failed.returncode, 2)
        self.assertEqual(self.snapshot(), before)
        profile.unlink()
        with closing(sqlite3.connect(self.home / "memory.db")) as c:
            c.execute("DROP TABLE distill_jobs")
            c.commit()
        before = self.snapshot()
        failed = self.cli("range", 1, 10)
        self.assertEqual(failed.returncode, 2)
        self.assertEqual(self.snapshot(), before)

    def test_missing_worker_column_prevents_registration_even_if_summary_reads(self):
        store = self.store()
        with store.write() as c:
            c.execute("ALTER TABLE distill_jobs DROP COLUMN lease_until")
        self.assertEqual(store.summary()["jobs"], {})  # the reviewer's counterexample
        before = self.snapshot()
        with self.assertRaises(sqlite3.OperationalError):
            self.plan(store, apply=True, expected_target=recovery.target_identity(store))
        self.assertEqual(self.snapshot(), before)
        old = self.old_runtime()
        prior_store, runtime = recovery.open_store(old, self.home)
        with self.assertRaises(sqlite3.OperationalError):
            recovery.range_plan(prior_store, runtime, 82303, 84439, apply=True,
                                expected_target=recovery.target_identity(prior_store))
        self.assertEqual(self.snapshot(), before)

    def test_schema_change_between_plan_and_write_is_checked_inside_transaction(self):
        store = self.store()
        wanted = self.plan(store)["target_sha256"]
        real_write = store.write
        def changed_write():
            with closing(sqlite3.connect(self.home / "memory.db")) as c:
                c.execute("ALTER TABLE distill_jobs DROP COLUMN lease_until")
                c.commit()
            return real_write()
        with mock.patch.object(store, "write", side_effect=changed_write), self.assertRaises(sqlite3.OperationalError):
            self.plan(store, apply=True, expected_target=wanted)
        with closing(store.connect(readonly=True)) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) AS n FROM distill_meta WHERE key LIKE 'backfill:%'").fetchone()["n"], 0)

    def finish(self, store, ident, *, graph="committed", lessons=None):
        store.enqueue_rows([self.row(ident)])
        job = store.claim(now=100)
        result = {**EMPTY, "lessons": lessons or []}
        store.finish(job["work_key"], job["lease_token"], result, now=101)
        store.delivery(job["work_key"], graph=graph, markdown="done")
        return job["work_key"]

    def test_three_committed_one_rejected_are_not_final_completion(self):
        store = self.store()
        for ident in (1, 2, 3):
            self.finish(store, ident, lessons=[{"text": "protocol candidate"}])
        rejected = self.finish(store, 4, graph="rejected")
        code, result = self.status()
        self.assertEqual(code, 0)
        layers = result["summary"]["stages"]
        self.assertEqual(layers["extraction"], {"processed": 4})
        self.assertEqual(layers["graph"]["delivery_records"]["committed"], 3)
        self.assertEqual(layers["graph"]["maintenance_work_keys"], [rejected])
        self.assertEqual(layers["candidate_projection"]["durable_lessons"], 3)
        self.assertEqual(layers["qualification"]["status"], "uninitialized")
        self.assertEqual(layers["publication"]["status"], "disabled")
        self.assertEqual(layers["final_completion"], "not_established")

    def test_corrupt_result_preserves_other_stage_counts_and_no_replay(self):
        store = self.store()
        self.finish(store, 1, graph="unknown")
        broken = self.finish(store, 2)
        with store.write() as c:
            c.execute("UPDATE distill_jobs SET result_json='broken' WHERE work_key=?", (broken,))
        code, result = self.status()
        self.assertEqual(code, 0)  # semantic degradation is not scheduler execution failure
        layers = result["summary"]["stages"]
        self.assertEqual(layers["status"], "degraded")
        self.assertEqual(layers["graph"]["delivery_records"]["unknown"], 1)
        self.assertEqual(layers["problems"][0]["work_key"], broken)

    def test_qualification_tables_and_policy_share_actual_producer_schema(self):
        store = self.store()
        sediment = load("distill_recovery_sediment", "scripts/kb/sediment_state.py")
        qualifications = sediment.State(self.home, initialize=True)
        qualifications.record("a" * 64, "b" * 64, "needs_evidence")
        code, result = self.status()
        self.assertEqual(code, 0)
        self.assertEqual(result["summary"]["stages"]["qualification"]["results"], {"needs_evidence": 1})
        profile = {"schema": "sulde-scheduled-publication-v1", "enabled": True, "backend": "sqlite",
                   "store_id": store.target.store_id, "routing_epoch": 0, "max_candidates": 1}
        (self.home / "auto-sediment-policy.json").write_text(json.dumps(profile), encoding="utf-8")
        code, result = self.status()
        self.assertEqual(result["summary"]["stages"]["publication"]["status"], "enabled")
        profile["store_id"] = "wrong"
        (self.home / "auto-sediment-policy.json").write_text(json.dumps(profile), encoding="utf-8")
        code, result = self.status()
        self.assertEqual(code, 0)
        self.assertEqual(result["summary"]["stages"]["publication"]["status"], "unavailable")

    def test_partial_qualification_schema_is_reported_without_repair(self):
        store = self.store()
        with store.write() as c:
            c.execute("CREATE TABLE qualifications(status TEXT)")
        code, result = self.status()
        self.assertEqual(code, 0)
        self.assertEqual(result["summary"]["stages"]["qualification"]["status"], "partial_schema")

    def test_broken_qualification_columns_keep_healthy_extraction_visible(self):
        store = self.store()
        self.finish(store, 1)
        with store.write() as c:
            c.execute("CREATE TABLE qualifications(wrong TEXT)")
            c.execute("CREATE TABLE qualification_budget(wrong TEXT)")
        code, result = self.status()
        self.assertEqual(code, 0)
        layers = result["summary"]["stages"]
        self.assertEqual(layers["extraction"], {"processed": 1})
        self.assertEqual(layers["qualification"]["status"], "unavailable")

    def graph_fixture(self):
        store = self.store()
        with store.write() as c:
            c.execute("CREATE TABLE mem_entities(name TEXT PRIMARY KEY,type TEXT,first_seen TEXT)")
            c.execute("INSERT INTO mem_entities VALUES ('shared','流程','2026-01-01')")
        store.enqueue_rows([self.row(1)])
        job = store.claim(now=100)
        result = {"entities": [{"name": "shared", "type": "任务"}],
                  "edges": [{"src": "shared", "rel": "mentions", "dst": "shared", "entry_id": 1, "confidence": .5}],
                  "lessons": []}
        store.finish(job["work_key"], job["lease_token"], result, now=101)
        store.delivery(job["work_key"], graph="rejected", markdown="done")
        (self.home / "distill-rejected.jsonl").write_text(json.dumps({**result, "reason": "conflict"}) + "\n", encoding="utf-8")
        return store, job["work_key"]

    def test_graph_plan_binds_conflict_sources_and_never_applies_a_type_guess(self):
        store, key = self.graph_fixture()
        before = self.snapshot()
        plan = review.graph_plan(store, key)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(plan["status"], "needs_evidence")
        self.assertEqual(len(plan["rejection_line_sha256"]), 1)
        self.assertEqual(plan["source_binding"], "matched")
        conflict = plan["type_conflicts"][0]
        self.assertEqual((conflict["current_type"], conflict["proposed_type"]), ("流程", "任务"))
        self.assertEqual(conflict["source_entry_ids"], [1])
        self.assertNotIn("shared", json.dumps(plan))
        self.assertFalse(plan["applied"])
        result = self.cli("graph", key)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["request_sha256"], plan["request_sha256"])
        self.assertEqual(self.snapshot(), before)

    def test_changed_source_or_forged_work_identity_is_rejected_without_writes(self):
        store, key = self.graph_fixture()
        with store.write() as c:
            c.execute("UPDATE mem_entries SET content='changed' WHERE id=1")
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "source binding"):
            review.graph_plan(store, key)
        self.assertEqual(self.snapshot(), before)
        with store.write() as c:
            c.execute("UPDATE distill_jobs SET scope_json='[\"wrong\"]' WHERE work_key=?", (key,))
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "identity"):
            review.graph_plan(store, key)
        self.assertEqual(self.snapshot(), before)

    def test_same_type_still_requires_semantic_evidence_and_keeps_rejection(self):
        store, key = self.graph_fixture()
        with store.write() as c:
            c.execute("UPDATE mem_entities SET type='任务'")
        before = self.snapshot()
        plan = review.graph_plan(store, key)
        self.assertEqual(plan["type_conflicts"], [])
        self.assertEqual(plan["status"], "needs_evidence")
        self.assertEqual(plan["graph_delivery"], "rejected")
        self.assertEqual(self.snapshot(), before)

    def test_graph_edge_cannot_claim_another_jobs_source(self):
        store, key = self.graph_fixture()
        self.row(999)
        with store.write() as c:
            raw = c.execute("SELECT result_json FROM distill_jobs WHERE work_key=?", (key,)).fetchone()["result_json"]
            result = json.loads(raw)
            result["edges"][0]["entry_id"] = 999
            c.execute("UPDATE distill_jobs SET result_json=? WHERE work_key=?", (json.dumps(result), key))
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "outside this work"):
            review.graph_plan(store, key)
        self.assertEqual(self.snapshot(), before)


if __name__ == "__main__":
    unittest.main()
