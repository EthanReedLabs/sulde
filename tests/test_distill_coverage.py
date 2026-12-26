"""Functional coverage/recovery tests; providers here are protocol fixtures."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


state = load("coverage_state", "scripts/kb/distill_state.py")
distill = load("coverage_distill", "scripts/kb/auto-distill.py")
EMPTY = {"entities": [], "edges": [], "lessons": []}


class CoverageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.environment = mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(self.home)})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.explicit = os.environ.pop("SULDE_STORAGE_CONFIG", None)
        self.addCleanup(self.restore_config)
        with sqlite3.connect(self.home / "memory.db") as c:
            c.execute("CREATE TABLE mem_entries(id INTEGER PRIMARY KEY,role TEXT,content TEXT,project TEXT,"
                      "session_id TEXT,source_host TEXT,ts TEXT,content_hash TEXT)")

    def restore_config(self):
        if self.explicit is not None:
            os.environ["SULDE_STORAGE_CONFIG"] = self.explicit

    def add(self, ident, *, project="p", session="codex:s", content="confirmed diagnostic observation"):
        row = {"id": ident, "role": "assistant", "content": content, "project": project,
               "session_id": session, "source_host": "codex", "ts": "2026-01-01T00:00:00Z",
               "content_hash": hashlib.sha256(content.encode()).hexdigest()}
        with sqlite3.connect(self.home / "memory.db") as c:
            c.execute("INSERT INTO mem_entries VALUES (:id,:role,:content,:project,:session_id,:source_host,:ts,:content_hash)", row)
        return row

    def run_main(self, *arguments, provider=None, annotation=None):
        with mock.patch.object(sys, "argv", ["auto-distill", *arguments]), \
             mock.patch.object(distill, "run_llm", provider or mock.Mock(return_value=json.dumps(EMPTY))), \
             mock.patch.object(distill, "annotate", annotation or mock.Mock(return_value={"entities_inserted": 0, "inserted": 0})):
            return distill.main()

    def test_large_window_registers_skipped_actual_sources_before_scan_advances(self):
        for ident in range(1, 310):
            self.add(ident * 11)
        self.assertEqual(self.run_main(), 0)
        store = state.Store(self.home)
        report = store.summary()
        self.assertEqual(report["scan_id"], 309 * 11)
        # The 9 rows skipped by the latest-first 300-row window were durably
        # registered and scanned; sparse IDs must not become 98 phantom rows.
        self.assertEqual(sum(report["coverage"].values()), 309)
        self.assertEqual(len(store.ranges(include_complete=True)), 1)
        while not store.summary()["tracked_coverage_complete"]:
            self.assertEqual(self.run_main(), 0)
        self.assertEqual(store.summary()["coverage"], {"processed": 309})

    def test_small_project_tail_is_processed_and_prompt_keeps_identity(self):
        self.add(1, project="frontend", session="codex:one")
        self.add(2, project="backend", session="codex:two")
        prompts = []
        def provider(_command, prompt):
            prompts.append(prompt)
            return json.dumps(EMPTY)
        self.assertEqual(self.run_main(provider=provider), 0)
        self.assertEqual(self.run_main(provider=provider), 0)
        self.assertEqual(len(prompts), 2)
        self.assertTrue(all(("frontend" in p) != ("backend" in p) for p in prompts))
        self.assertTrue(all('"source_host": "codex"' in p and '"ts":' in p for p in prompts))
        self.assertEqual(state.Store(self.home).summary()["coverage"], {"processed": 2})

    def test_same_source_reenqueue_is_idempotent_and_does_not_rewrite_results(self):
        row = self.add(7)
        store = state.Store(self.home)
        self.assertEqual(len(store.enqueue_rows([row], scan_to=7)), 1)
        self.assertEqual(store.enqueue_rows([row], scan_to=7), [])
        job = store.claim(now=100)
        store.finish(job["work_key"], job["lease_token"], EMPTY, now=101)
        self.assertIsNone(store.claim(now=102))
        self.assertEqual(len(store.completed()), 1)

    def test_source_conflict_rolls_back_whole_enqueue_and_cursor(self):
        row = self.add(2)
        store = state.Store(self.home)
        store.initialize_cursor(0)
        store.enqueue_rows([row], scan_to=2)
        new = self.add(3)
        with self.assertRaisesRegex(state.StateError, "source changed"):
            store.enqueue_rows([new, {**row, "content": "changed"}], scan_to=3)
        self.assertEqual(store.summary()["scan_id"], 2)
        self.assertEqual(sum(store.summary()["coverage"].values()), 1)

    def test_expired_worker_cannot_finish_reclaimed_work(self):
        store = state.Store(self.home)
        store.enqueue_rows([self.add(1)])
        old = store.claim(now=100, lease_seconds=2)
        new = store.claim(now=103)
        with self.assertRaisesRegex(state.StateError, "stale"):
            store.finish(old["work_key"], old["lease_token"], EMPTY, now=104)
        store.finish(new["work_key"], new["lease_token"], EMPTY, now=104)
        self.assertEqual(store.summary()["coverage"], {"processed": 1})

    def test_two_claimers_have_one_actual_owner(self):
        store = state.Store(self.home)
        store.enqueue_rows([self.add(1)])
        barrier = threading.Barrier(2)
        claims = []
        def claim():
            local = state.Store(self.home)
            barrier.wait()
            claims.append(local.claim(now=100))
        threads = [threading.Thread(target=claim) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        self.assertEqual(sum(job is not None for job in claims), 1)

    def test_processing_failure_retains_source_and_has_bounded_retry(self):
        store = state.Store(self.home)
        store.enqueue_rows([self.add(1)])
        for attempt in range(3):
            now = 100 + attempt * 400
            job = store.claim(now=now)
            self.assertIsNotNone(job)
            store.fail(job["work_key"], job["lease_token"], "provider_unavailable", now=now)
            self.assertIsNone(store.claim(now=now + 10))
        self.assertIsNone(store.claim(now=5000))
        self.assertEqual(store.summary()["coverage"], {"queued": 1})

    def test_result_survives_failed_projection_without_another_model_call(self):
        self.add(1)
        provider = mock.Mock(return_value=json.dumps(EMPTY))
        with mock.patch.object(distill, "project_candidates", side_effect=OSError("fixture")):
            self.assertEqual(self.run_main(provider=provider), 0)
        self.assertEqual(self.run_main(provider=provider), 0)
        self.assertEqual(provider.call_count, 1)
        self.assertIn("distill-work:", (self.home / "distill-candidates.md").read_text())

    def test_unknown_graph_delivery_is_not_automatically_replayed(self):
        self.add(1)
        annotation = mock.Mock(side_effect=distill.DistillError("response missing"))
        self.assertEqual(self.run_main(annotation=annotation), 0)
        self.assertEqual(self.run_main(annotation=annotation), 0)
        self.assertEqual(annotation.call_count, 1)
        job = state.Store(self.home).completed(include_delivered=True)[0]
        self.assertEqual(job["delivery"]["graph"], "unknown")
        self.assertEqual(job["delivery"]["markdown"], "done")

    def test_candidate_projection_is_idempotent_and_preserves_old_reviews(self):
        path = self.home / "distill-candidates.md"
        path.write_text("historical reviewed entry\n", encoding="utf-8")
        distill.project_candidates(path, "a" * 64, [])
        first = path.read_bytes()
        distill.project_candidates(path, "a" * 64, [])
        self.assertEqual(path.read_bytes(), first)
        self.assertTrue(path.read_text().startswith("historical reviewed entry"))

    def test_legacy_cursor_does_not_claim_old_rows_processed(self):
        self.add(30)
        store = state.Store(self.home)
        store.initialize_cursor(25)
        report = store.summary()
        self.assertEqual(report["legacy_coverage_unknown_through"], 25)
        self.assertEqual(report["coverage"], {})

    def test_fair_lane_rotation_keeps_historical_work_visible(self):
        store = state.Store(self.home)
        store.enqueue_rows([self.add(50)], lane="recent")
        store.enqueue_rows([self.add(1)], lane="backfill")
        self.assertEqual(store.preferred_lane(), "recent")
        job = store.claim(now=100, lane=store.preferred_lane())
        store.finish(job["work_key"], job["lease_token"], EMPTY, now=101)
        self.assertEqual(store.preferred_lane(), "backfill")
        self.assertEqual(store.claim(now=102, lane=store.preferred_lane())["first_id"], 1)

    def test_scan_frontier_does_not_claim_queued_or_missing_sources_processed(self):
        store = state.Store(self.home)
        store.initialize_cursor(0)
        first, second, third = [self.add(ident) for ident in (3, 70, 900)]
        store.enqueue_rows([first], scan_to=900)
        job = store.claim(now=100)
        store.finish(job["work_key"], job["lease_token"], EMPTY, now=101)
        self.assertEqual(store.summary()["processed_id"], 3)
        store.enqueue_rows([second, third])
        self.assertEqual(store.summary()["processed_id"], 3)
        job = store.claim(now=102)
        store.finish(job["work_key"], job["lease_token"], EMPTY, now=103)
        self.assertEqual(store.summary()["processed_id"], 900)

    def test_pending_ranges_are_not_reported_as_completed_coverage(self):
        store = state.Store(self.home)
        key = store.register_range(0, 300)
        self.assertFalse(store.summary()["tracked_coverage_complete"])
        self.assertEqual(store.summary()["pending_ranges"], 1)
        store.advance_range(key, 300, 300)
        self.assertTrue(store.summary()["tracked_coverage_complete"])

    def test_existing_schema_initialization_is_read_only(self):
        store = state.Store(self.home)
        with mock.patch.object(store, "write", side_effect=AssertionError("unexpected DDL")):
            store.ensure()

    def test_generator_version_has_independent_coverage_and_work_identity(self):
        row = self.add(1)
        store = state.Store(self.home)
        old = store.enqueue_rows([row])[0]
        old_range = store.register_range(0, 10)
        with mock.patch.object(state, "GENERATOR_VERSION", "2"):
            new = store.enqueue_rows([row])[0]
            new_range = store.register_range(0, 10)
            self.assertNotEqual(old, new)
            self.assertNotEqual(old_range, new_range)
            self.assertEqual([item[0] for item in store.ranges()], [new_range])
            self.assertEqual(store.claim(now=100)["work_key"], new)
        with store.connect(readonly=True) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM distill_coverage").fetchone()[0], 2)

    def test_oversized_source_is_durably_deferred_without_blocking_other_work(self):
        self.add(1)
        self.add(2, content="x" * (distill.MAX_CHARS + 1))
        provider = mock.Mock(return_value=json.dumps(EMPTY))
        self.assertEqual(self.run_main(provider=provider), 0)
        store = state.Store(self.home)
        self.assertEqual(store.summary()["coverage"], {"deferred": 1, "processed": 1})
        self.assertEqual(provider.call_count, 1)
        self.assertNotIn("x" * 100, provider.call_args[0][1])
        self.assertFalse(store.summary()["tracked_coverage_complete"])
        self.assertEqual(self.run_main(provider=provider), 0)
        self.assertEqual(provider.call_count, 1)

    def test_known_task_metadata_groups_separately_and_unknown_stays_unknown(self):
        for ident in (1, 2, 3):
            self.add(ident)
        with sqlite3.connect(self.home / "memory.db") as c:
            c.execute("CREATE TABLE mem_entry_sources(entry_id INTEGER PRIMARY KEY,source_json TEXT)")
            for ident in (1, 2):
                c.execute("INSERT INTO mem_entry_sources VALUES (?,?)", (ident, json.dumps({
                    "task_id": f"task-{ident}", "task_version": "3"})))
        rows = distill.read_rows(self.home / "memory.db", 0)
        self.assertEqual([row.get("task_id", "unknown") for row in rows], ["task-1", "task-2", "unknown"])
        prompts = []
        def provider(_command, prompt):
            prompts.append(prompt)
            return json.dumps(EMPTY)
        for _ in range(3):
            self.assertEqual(self.run_main(provider=provider), 0)
        self.assertEqual(len(prompts), 3)
        self.assertTrue(all(not ("task-1" in p and "task-2" in p) for p in prompts))

    def test_corrupt_projection_does_not_strand_persisted_results(self):
        self.add(1)
        provider = mock.Mock(return_value=json.dumps(EMPTY))
        with mock.patch.object(distill, "project_candidates", side_effect=OSError("fixture")):
            self.assertEqual(self.run_main(provider=provider), 0)
        broken = b'{"last_id":broken'
        (self.home / "distill-state.json").write_bytes(broken)
        self.assertEqual(self.run_main(provider=provider), 0)
        self.assertEqual(provider.call_count, 1)
        self.assertEqual(list(self.home.glob("distill-state.invalid.*.json"))[0].read_bytes(), broken)
        self.assertIn("distill-work:", (self.home / "distill-candidates.md").read_text())

    def test_result_and_processed_state_commit_together_or_recover_together(self):
        store = state.Store(self.home)
        store.enqueue_rows([self.add(1)], scan_to=1)
        job = store.claim(now=100)
        with store.write() as c:
            c.execute("CREATE TRIGGER fixture_disk_failure BEFORE UPDATE ON distill_coverage "
                      "BEGIN SELECT RAISE(ABORT, 'injected storage failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            store.finish(job["work_key"], job["lease_token"], EMPTY, now=101)
        persisted = store.get(job["work_key"])
        self.assertEqual(persisted["status"], "processing")
        self.assertIsNone(persisted["result"])
        self.assertEqual(store.summary()["coverage"], {"queued": 1})
        with store.write() as c:
            c.execute("DROP TRIGGER fixture_disk_failure")
        store.finish(job["work_key"], job["lease_token"], EMPTY, now=102)
        self.assertEqual(store.get(job["work_key"])["result"], EMPTY)
        self.assertEqual(store.summary()["coverage"], {"processed": 1})

    def processed_candidate(self, ident=1):
        store = state.Store(self.home)
        row = self.add(ident, project=f"project-{ident}")
        store.enqueue_rows([row])
        job = store.claim(now=100)
        lesson = {"text": f"durable lesson {ident}", "problem_type": "workflow", "task_context": "fixture task",
                  "symptom": "fixture observation", "root_cause": "inconclusive", "evidence_status": "inconclusive",
                  "evidence_entry_ids": [ident]}
        for key in ("route_positive", "route_negative", "outcome_positive", "outcome_negative"):
            lesson[key] = {"text": "constructed fixture", "reason": "protocol only", "source": "constructed"}
        store.finish(job["work_key"], job["lease_token"], {**EMPTY, "lessons": [lesson]}, now=101)
        store.delivery(job["work_key"], graph="unknown", markdown="done")
        return job

    def test_lost_projection_recovers_durable_candidates_idempotently_and_keeps_waiting_state(self):
        self.processed_candidate()
        with mock.patch.object(sys, "path", [str(ROOT / "scripts/kb"), *sys.path]):
            sediment = load("coverage_projection_consumer", "scripts/kb/auto-sediment.py")
        qualification = load("coverage_projection_state", "scripts/kb/sediment_state.py")
        path = self.home / "distill-candidates.md"
        with mock.patch.object(distill, "run_llm", side_effect=AssertionError("model replay")), \
             mock.patch.object(distill, "annotate", side_effect=AssertionError("graph replay")):
            first = distill.rebuild_candidate_projection(self.home)
            self.assertEqual(first["restored"], 1)
            candidate = sediment.load_candidates_from_lines(path.read_text().splitlines(keepends=True))[0]
            bound = qualification.digest({"lesson": candidate.lesson, "context_sha256": candidate.context_sha256})
            source = qualification.digest({"source": "fixture"})
            ledger = qualification.State(self.home)
            ledger.record(bound, source, "needs_evidence", now=100)
            before = path.read_bytes()
            self.assertEqual(distill.rebuild_candidate_projection(self.home)["restored"], 0)
            self.assertEqual(path.read_bytes(), before)
            path.unlink()
            self.assertEqual(distill.rebuild_candidate_projection(self.home)["restored"], 1)
            restored = sediment.load_candidates_from_lines(path.read_text().splitlines(keepends=True))[0]
            self.assertEqual(restored.context_sha256, candidate.context_sha256)
            self.assertFalse(ledger.due(bound, source, now=100000)["due"])
            self.assertFalse(first["publication_verified"])

    def test_projection_recovery_preserves_handwritten_legacy_lines_and_progresses_with_budget(self):
        self.processed_candidate(1)
        self.processed_candidate(2)
        path = self.home / "distill-candidates.md"
        legacy = "# Handwritten legacy notes\n\nKeep this reviewed line unchanged.\n"
        path.write_text(legacy, encoding="utf-8")
        self.assertEqual(distill.rebuild_candidate_projection(self.home, max_jobs=1)["restored"], 1)
        self.assertEqual(distill.rebuild_candidate_projection(self.home, max_jobs=1)["restored"], 1)
        before = path.read_bytes()
        self.assertEqual(distill.rebuild_candidate_projection(self.home, max_jobs=1)["restored"], 0)
        self.assertEqual(path.read_bytes(), before)
        self.assertTrue(path.read_text().startswith(legacy))
        self.assertEqual(path.read_text().count("<!-- distill-work:"), 2)

    def test_invalid_utf8_projection_is_preserved_before_source_recovery(self):
        self.processed_candidate()
        path = self.home / "distill-candidates.md"
        raw = b"\x80immutable invalid legacy bytes"
        path.write_bytes(raw)
        self.assertEqual(distill.rebuild_candidate_projection(self.home)["restored"], 1)
        self.assertIn("durable lesson", path.read_text())
        self.assertEqual(next(self.home.glob("distill-candidates.invalid.*.md")).read_bytes(), raw)


if __name__ == "__main__":
    unittest.main()


class ActualSourceScopeTests(unittest.TestCase):
    def test_capture_nested_scope_reaches_clusters_and_durable_jobs(self):
        import runpy
        with tempfile.TemporaryDirectory() as directory:
            home=Path(directory)
            project=home/'scope-fixture';project.mkdir()
            with mock.patch.dict(os.environ,{'SULDE_KB_HOME':str(home),'SULDE_STORAGE_CONFIG':''}):
                sys.path.insert(0,str(ROOT/'tools/kb-index'))
                import memory
                memory.initialize()
                capture=runpy.run_path(str(ROOT/'hooks/lib/mem_capture.py'))
                for index, version in enumerate(('v1','v2')):
                    capture['run']({'prompt':'该任务具有明确的来源、项目约束以及当前任务版本，应将两轮内容分别处理。 '+version,'session_id':'shared-session','cwd':str(project),
                                    'memory_scope':{'project':project.name,'task_id':'task-x','version':version}})
                rows=distill.read_rows(home/'memory.db',0)
                self.assertEqual({r['task_version'] for r in rows},{'v1','v2'})
                self.assertEqual({r['task_id'] for r in rows},{'task-x'})
                jobs=state.Store(home).enqueue_rows(rows,scan_to=max(r['id'] for r in rows))
                self.assertEqual(len(jobs),2)
                prompts=[]
                def provider(_command,prompt):
                    prompts.append(prompt);return json.dumps(EMPTY)
                with mock.patch.object(sys,'argv',['auto-distill']),mock.patch.object(distill,'run_llm',side_effect=provider):
                    self.assertEqual(distill.main(),0)
                    self.assertEqual(distill.main(),0)
                self.assertEqual(len(prompts),2)
                self.assertTrue(all(('v1' in p)!=('v2' in p) for p in prompts))
