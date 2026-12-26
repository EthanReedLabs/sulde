"""Opt-in actual PostgreSQL memory tests in this suite's disposable memory_<id> DB.

TinyBoundary verifies adapter behavior only; it is not semantic/model quality proof.
"""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
import threading
import unittest
from unittest import mock
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools/kb-index"))
import memory
import pg_memory
import storage


class TinyBoundary:
    def vector(self, text):
        return [1.0 if "timeout" in text or "超时" in text else 0.1,
                1.0 if "storage" in text or "存储" in text else 0.1, 0.3]

    def embed(self, texts):
        return iter(self.vector(text) for text in texts)

    def query_embed(self, text):
        return iter([self.vector(text)])


class ImportTests(unittest.TestCase):
    def test_import_does_not_require_driver_or_open_database(self):
        spec = importlib.util.spec_from_file_location("standalone_pg_memory", ROOT / "tools/kb-index/pg_memory.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertTrue(callable(module.add_memory))
        with self.assertRaises(ValueError):
            module._scope([])


@unittest.skipUnless(os.environ.get("SULDE_TEST_PG_CONFIG"), "explicit isolated PostgreSQL fixture required")
class PostgresMemoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        from psycopg import sql
        from psycopg.conninfo import make_conninfo
        cls.pg, cls.pg_sql = psycopg, sql
        fixture = Path(os.environ["SULDE_TEST_PG_CONFIG"]).resolve()
        with mock.patch.dict(os.environ, {"SULDE_STORAGE_CONFIG": str(fixture)}):
            server = storage.resolve()
        if server.backend != "postgres":
            raise RuntimeError("explicit isolated PostgreSQL fixture required")
        cls.server_dsn = server.dsn
        cls.database_name = "memory_" + uuid.uuid4().hex
        with psycopg.connect(cls.server_dsn, autocommit=True, connect_timeout=5) as admin:
            admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(cls.database_name)))
        cls.addClassCleanup(cls.remove_database)
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.home = Path(cls.tmp.name)
        config = cls.home / "storage.json"
        config.write_text(json.dumps({"schema": "sulde-storage-v1", "backend": "postgres",
            "store_id": cls.database_name, "dsn": make_conninfo(cls.server_dsn, dbname=cls.database_name)}))
        config.chmod(0o600)
        cls.env = mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(cls.home), "SULDE_STORAGE_CONFIG": str(config),
                                               "SULDE_RERANK": "off"})
        cls.env.start()
        cls.addClassCleanup(cls.env.stop)
        cls.target = storage.resolve()
        storage.ensure_pg(cls.target)

    @classmethod
    def remove_database(cls):
        with cls.pg.connect(cls.server_dsn, autocommit=True, connect_timeout=5) as admin:
            admin.execute(cls.pg_sql.SQL("DROP DATABASE {} WITH (FORCE)").format(cls.pg_sql.Identifier(cls.database_name)))

    def setUp(self):
        self.db = storage.connect_pg(self.target)
        self.addCleanup(self.db.close)
        with self.db:
            self.db.execute("TRUNCATE memory.mem_annotation_receipts,memory.mem_entities,memory.mem_entries RESTART IDENTITY CASCADE")
            self.db.execute("DELETE FROM memory.mem_capture_state")
            if self.db.execute("SELECT to_regclass('memory.mem_corrections') AS relation").fetchone()["relation"]:
                self.db.execute("DELETE FROM memory.mem_corrections")

    def add(self, text="timeout 超时 storage 存储", *, project="alpha", session="codex:original", source=None):
        return pg_memory.add_memory(self.db, project=project, session_id=session, source_host="codex",
            role="assistant", content=text, content_hash=hashlib.sha256(text.encode()).hexdigest(),
            ts="2026-11-15T00:00:00Z", source=source)

    def search(self, text="timeout", **kwargs):
        return pg_memory.search_memory(self.db, text, model=TinyBoundary, model_id="fixture:tiny-v1", **kwargs)

    def test_atomic_source_capture_cursor_rollback_and_recovery(self):
        source = {"type": "assistant_statement", "sha256": "a" * 64, "truncated": False}
        with self.assertRaisesRegex(RuntimeError, "injected"):
            with self.db:
                self.add(source=source)
                memory.set_capture_offset(self.db, "fixture.jsonl", 29)
                raise RuntimeError("injected before commit")
        self.assertEqual(self.db.execute("SELECT count(*) n FROM memory.mem_entries").fetchone()["n"], 0)
        self.assertEqual(memory.capture_offset(self.db, "fixture.jsonl"), 0)
        self.db.rollback()
        with self.db:
            identity = self.add(source=source)
            memory.set_capture_offset(self.db, "fixture.jsonl", 29)
        self.assertEqual(memory.entry_source(self.db, identity), source)
        self.assertEqual(memory.capture_offset(self.db, "fixture.jsonl"), 29)
        self.assertFalse((self.home / "memory.db").exists())

    def test_actual_capture_entry_uses_pg_without_sqlite_file(self):
        transcript = self.home / "session.jsonl"
        transcript.write_text(json.dumps({"uuid": "actual-capture", "message": {"role": "assistant",
            "content": [{"type": "text", "text": "A PostgreSQL public observation with enough diagnostic context."}]}}) + "\n")
        capture = runpy.run_path(str(ROOT / "hooks/lib/mem_capture.py"))
        self.assertEqual(capture["run"]({"prompt": "继续", "session_id": "pg-capture",
            "client": "codex", "cwd": str(self.home / "fixture"), "transcript_path": str(transcript)}), 1)
        rows = self.db.execute("SELECT e.*,s.source_json FROM memory.mem_entries e JOIN memory.mem_entry_sources s ON s.entry_id=e.id").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(json.loads(rows[0]["source_json"])["event_id"], "actual-capture")
        self.assertFalse((self.home / "memory.db").exists())

    def test_actual_harvest_entry_commits_pg_cursor_and_visible_sources_once(self):
        source = self.home / "rollout-pg-fixture.jsonl"
        def event(text, channel):
            return {"type": "response_item", "payload": {"type": "message", "role": "assistant",
                "channel": channel, "content": [{"type": "output_text", "text": text}]}}
        source.write_text("".join(json.dumps(record) + "\n" for record in [
            event("Private analysis must not enter the memory domain.", "analysis"),
            event("A visible durable observation from the actual harvest entry.", "final")]))
        harvest = runpy.run_path(str(ROOT / "scripts/kb/codex-harvest.py"))
        with mock.patch.dict(harvest["run"].__globals__, {"rollout_files": lambda *_: [source]}):
            self.assertEqual(harvest["run"](7, False)["new_entries"], 1)
            self.assertEqual(harvest["run"](7, False)["new_entries"], 0)
        row = self.db.execute("SELECT e.content,s.source_json FROM memory.mem_entries e JOIN memory.mem_entry_sources s ON s.entry_id=e.id").fetchone()
        self.assertNotIn("Private", row["content"])
        self.assertEqual(json.loads(json.loads(row["source_json"])["ref"])["line"], 2)
        self.assertEqual(memory.capture_offset(self.db, "codex-lines:" + str(source)), 2)
        self.assertFalse((self.home / "memory.db").exists())

    def test_chinese_symbol_lexical_before_embedding_and_missing_model_is_explicit(self):
        with self.db:
            self.add("存储超时的恢复策略与 E_PIPE_READY 诊断", project="alpha")
        with mock.patch.object(sys, "stderr", io.StringIO()) as diagnostic:
            rows = pg_memory.search_memory(self.db, "E_PIPE_READY", scope_projects=["alpha"], model=None)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["retrieval_mode"], "lexical_degraded")
        self.assertIn("lexical_degraded", diagnostic.getvalue())
        self.assertEqual(rows[0]["evidence_status"], "historical_statement")
        rows = pg_memory.search_memory(self.db, "恢复策略", scope_projects=["alpha"], model=None)
        self.assertEqual(len(rows), 1)

    def test_legacy_prune_is_explicitly_unsupported_without_touching_pg(self):
        with self.db:
            self.add("A durable entry remains intact for the unsupported maintenance operation.")
        with self.assertRaisesRegex(ValueError,"unsupported_for_backend"):
            memory.prune_noise(self.db,apply=True)
        self.assertEqual(self.db.execute('SELECT count(*) n FROM memory.mem_entries').fetchone()['n'],1)

    def test_project_scope_filters_before_top_k_and_project_is_only_preference(self):
        with self.db:
            target = self.add("timeout lower frequency target", project="alpha")
            for number in range(110):
                self.add(f"timeout timeout timeout outside-{number}", project="beta", session=f"codex:other-{number}")
        scoped = self.search(scope_projects=["alpha"], limit=1)
        self.assertEqual([row["id"] for row in scoped], [target])
        unscoped = self.search("outside-1", project="alpha", limit=1)
        self.assertEqual(unscoped[0]["project"], "beta")
        self.assertFalse(self.search(scope_projects=["empty"]))

    def test_exact_vector_search_matches_reference_and_never_mixes_model_spaces(self):
        with self.db:
            first = self.add("timeout timeout", session="codex:first")
            second = self.add("storage storage", session="codex:second")
        self.assertEqual(pg_memory.embed_memory(self.db, model=TinyBoundary(), model_id="fixture:tiny-v1"), 2)
        rows = self.search(scope_projects=["alpha"], limit=2)
        self.assertEqual({row["id"] for row in rows}, {first, second})
        self.assertGreater(rows[0]["cosine"], rows[1]["cosine"])
        self.assertTrue(all(row["retrieval_mode"] == "hybrid_exact" for row in rows))
        self.db.rollback()
        with self.db:
            self.db.execute("UPDATE memory.mem_vectors SET model_id='unknown'")
        degraded = self.search(scope_projects=["alpha"], limit=2)
        self.assertTrue(degraded)
        self.assertTrue(all(row["retrieval_mode"] == "lexical_degraded" and row["cosine"] == 0 for row in degraded))

    def test_invalid_batch_does_not_partially_mark_embedded(self):
        with self.db:
            self.add("timeout first", session="codex:first")
            self.add("timeout second", session="codex:second")
        class InvalidBoundary:
            def embed(self, _):
                return iter([[1., 0.], [float("nan"), 1.]])
        with self.assertRaises(ValueError):
            pg_memory.embed_memory(self.db, model=InvalidBoundary(), model_id="fixture:invalid")
        self.db.rollback()
        rows = self.db.execute("SELECT embedded FROM memory.mem_entries").fetchall()
        self.assertEqual([row["embedded"] for row in rows], [0, 0])
        self.assertEqual(self.db.execute("SELECT count(*) n FROM memory.mem_vectors").fetchone()["n"], 0)

    def test_same_model_identity_cannot_change_dimension(self):
        with self.db:
            self.add("timeout first")
        pg_memory.embed_memory(self.db, model=TinyBoundary(), model_id="fixture:tiny-v1")
        with self.db:
            second = self.add("timeout second", session="codex:second")
        class OtherDimensions:
            def embed(self, _):
                return iter([[1., 0.]])
        with self.assertRaisesRegex(ValueError, "another dimension"):
            pg_memory.embed_memory(self.db, model=OtherDimensions(), model_id="fixture:tiny-v1")
        self.assertEqual(self.db.execute("SELECT embedded FROM memory.mem_entries WHERE id=%s", (second,)).fetchone()["embedded"], 0)

    def test_changed_source_vector_is_not_returned_as_compatible(self):
        with self.db:
            self.add("timeout first")
        pg_memory.embed_memory(self.db, model=TinyBoundary(), model_id="fixture:tiny-v1")
        with self.db:
            self.db.execute("UPDATE memory.mem_entries SET content='timeout changed source'")
        rows = self.search(scope_projects=["alpha"])
        self.assertEqual(rows[0]["retrieval_mode"], "lexical_degraded")
        self.assertEqual(rows[0]["cosine"], 0.)

    def test_session_alias_exclusion_and_relation_match_sqlite_contract(self):
        with self.db:
            own = self.add("timeout own recent", session="codex_original")
            other = self.add("timeout other session", session="claude:original")
        rows = self.search(session_id="codex:original", limit=5)
        self.assertNotIn(own, [row["id"] for row in rows])
        self.assertEqual(next(row for row in rows if row["id"] == other)["session_relation"], "other_session")

    def annotation(self, identity, *, status="current"):
        return {"extracted_by": "codex", "entities": [{"name": "queue", "type": "component"},
            {"name": "storage", "type": "component"}], "edges": [{"src": "queue", "rel": "depends_on", "dst": "storage",
            "entry_id": identity, "truth_status": status}]}

    def test_annotation_receipt_replays_and_conflicts_rollback(self):
        with self.db:
            identity = self.add("The queue currently depends on storage.")
        request = self.annotation(identity)
        result = pg_memory.annotate_memory(self.db, request)
        self.assertEqual(result["inserted"], 1)
        again = pg_memory.annotate_memory(self.db, request)
        self.assertTrue(again["replayed"])
        self.assertEqual(again["inserted"], 0)
        self.assertIsNotNone(pg_memory.verify_annotation_receipt(self.db, result["request_sha256"]))
        self.db.rollback()
        conflicting = self.annotation(identity, status="planned")
        with self.assertRaises(memory.AnnotationConflict):
            pg_memory.annotate_memory(self.db, conflicting)
        self.assertEqual(self.db.execute("SELECT count(*) n FROM memory.mem_annotation_receipts").fetchone()["n"], 1)

    def test_annotation_concurrency_one_result_and_no_false_facts(self):
        with self.db:
            identity = self.add("The queue currently depends on storage.")
        request = self.annotation(identity)
        barrier = threading.Barrier(2)
        results, errors = [], []
        def worker():
            conn = storage.connect_pg(self.target)
            try:
                barrier.wait(timeout=5)
                results.append(pg_memory.annotate_memory(conn, request))
            except Exception as error:
                errors.append(type(error).__name__)
            finally:
                conn.close()
        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertFalse(errors)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(sorted(result["inserted"] for result in results), [0, 1])
        graph = pg_memory.memory_graph(self.db, "queue", project="alpha")
        self.assertEqual(len(graph), 1)
        self.assertFalse(graph[0]["verified_current"])
        self.assertIn("来源声明", pg_memory.memory_associations(self.db, identity, "alpha")[0])
        self.assertEqual(pg_memory.memory_associations(self.db, identity, "beta"), [])
        self.assertEqual(len(pg_memory.recent_memory(self.db, project="alpha", role="assistant")), 1)

    def test_annotation_tampered_source_does_not_replay_receipt(self):
        with self.db:
            identity = self.add("The queue currently depends on storage.")
        request = self.annotation(identity)
        pg_memory.annotate_memory(self.db, request)
        with self.db:
            self.db.execute("UPDATE memory.mem_entries SET content='The original evidence was replaced.' WHERE id=%s", (identity,))
        with self.assertRaises(memory.AnnotationConflict):
            pg_memory.annotate_memory(self.db, request)

    def test_actual_pg_correction_scope_changes_candidates_without_rewriting_originals(self):
        import memory_current
        helper = runpy.run_path(str(ROOT / "hooks/lib/memory_source.py"))
        scope = {"project": "alpha", "task_id": "orders", "version": "v2"}
        old_text = "timeout remains unavailable in this orders task."
        new_text = "Correction: replace the old timeout requirement with a bounded timeout policy."
        identities = []
        with self.db:
            for text in (old_text, new_text):
                source = helper["message_source"](text, "user", 4000, scope=scope)
                identities.append(pg_memory.add_memory(self.db, project="alpha", session_id="codex:correction",
                    source_host="codex", role="user", content=text, content_hash=hashlib.sha256(text.encode()).hexdigest(),
                    ts="2026-11-15T00:00:00Z", source=source))
        relation = memory_current.register_correction(self.db, *identities, source["sha256"], scope=scope, evidence_quote=new_text)
        self.assertFalse(relation["verified_current"])
        rows = self.search(current_scope=scope)
        self.assertNotIn(identities[0], [row["id"] for row in rows])
        historical = self.search(current_scope={**scope, "task_id": "refunds"})
        self.assertIn(identities[0], [row["id"] for row in historical])
        unscoped = self.search()
        old_row = next(row for row in unscoped if row["id"] == identities[0])
        self.assertEqual(old_row["currentness"]["currentness"], "scoped_correction_declared")
        self.assertEqual(self.db.execute("SELECT content FROM memory.mem_entries WHERE id=%s", (identities[0],)).fetchone()["content"], old_text)

    def test_pg_correction_corruption_is_advisory_and_search_keeps_working(self):
        import memory_current
        with self.db:
            old = self.add("timeout usable observation remains searchable")
            new = self.add("timeout second observation remains searchable", session="codex:next")
            memory_current.initialize(self.db)
            self.db.execute("INSERT INTO memory.mem_corrections VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                ("0"*64, old, new, "1"*64, "2"*64, "supersedes", "alpha", "orders", "v2", "{broken-json",
                 "an invalid stored projection", "declared", "fixture", "2026-11-15T00:00:00Z"))
        rows = self.search(current_scope={"project":"alpha", "task_id":"orders", "version":"v2"})
        self.assertTrue(rows)
        self.assertEqual(rows[0]["evidence_status"], "historical_statement")

    def test_fleet_activity_uses_actual_pg_and_ignores_retired_sqlite(self):
        from datetime import datetime, timezone
        with self.db:
            self.add("A visible fleet source row for this session.")
        import sqlite3
        retired = self.home / "memory.db"
        with sqlite3.connect(retired) as old:
            old.executescript("CREATE TABLE mem_entries(project,session_id,ts); INSERT INTO mem_entries VALUES('wrong','legacy','2026-11-15T00:00:00Z');")
        try:
            fleet = runpy.run_path(str(ROOT / "scripts/kb/fleet.py"))
            activity = fleet["_session_activity"](retired, datetime(2026, 11, 15, 12, tzinfo=timezone.utc))
            self.assertEqual(activity["alpha"]["sessions_24h"], 1)
            self.assertNotIn("wrong", activity)
        finally:
            retired.unlink()

    def test_fleet_invalid_or_timezone_missing_timestamps_are_unknown_not_zero(self):
        from datetime import datetime, timezone
        with self.db:
            self.add("A visible source row with known observation time.")
            self.add("A source row whose time is unparseable.", session="codex:invalid")
            self.db.execute("UPDATE memory.mem_entries SET ts='not-a-time' WHERE session_id='codex:invalid'")
        fleet = runpy.run_path(str(ROOT / "scripts/kb/fleet.py"))
        activity = fleet["_session_activity"](self.home / "memory.db", datetime(2026,11,15,12,tzinfo=timezone.utc))
        self.assertIsNone(activity["alpha"]["sessions_24h"])
        self.assertEqual(activity["alpha"]["sessions_24h_lower_bound"], 1)
        self.assertEqual(activity["alpha"]["unknown_timestamps"], 1)
        self.assertEqual(activity["alpha"]["memory_activity"], "partial")

    def test_derived_recall_priority_keeps_user_rule_before_process_narration(self):
        texts = [("user", "请求超时必须作用于全部调用方，并且保留当前项目私有约束。"),
                 ("assistant", "我会先检查超时相关代码与调用方，然后整理下一步工作。")]
        ids = []
        with self.db:
            for role, text in texts:
                ids.append(pg_memory.add_memory(self.db, project="alpha", session_id="codex:priority", source_host="codex",
                    role=role, content=text, content_hash=hashlib.sha256(text.encode()).hexdigest(), ts="2026-11-15T00:00:00Z"))
        rows = self.search("超时", limit=2)
        self.assertEqual([row["id"] for row in rows], ids)
        self.assertEqual(rows[1]["recall_priority"]["kind"], "low_increment_process")


if __name__ == "__main__":
    unittest.main()
