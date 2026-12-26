"""Opt-in functional tests against a dedicated, disposable PostgreSQL fixture.

Set SULDE_TEST_PG_CONFIG to an explicitly authorized test server configuration.
This suite creates and drops only its own coverage_<random> database. Providers
are local protocol mocks; no real model, production store or scheduler is used.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock
import uuid

from tests.test_distill_coverage import EMPTY, distill, state


@unittest.skipUnless(os.environ.get("SULDE_TEST_PG_CONFIG"), "explicit isolated PostgreSQL fixture required")
class PostgresCoverageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import psycopg
        from psycopg import sql
        from psycopg.conninfo import make_conninfo
        cls.pg, cls.pg_sql = psycopg, sql
        root = Path(__file__).resolve().parents[1]
        cls.storage = SimpleNamespace(**runpy.run_path(str(root / "tools/kb-index/storage.py")))
        fixture = Path(os.environ["SULDE_TEST_PG_CONFIG"]).resolve()
        with mock.patch.dict(os.environ, {"SULDE_STORAGE_CONFIG": str(fixture)}):
            server = cls.storage.resolve()
        if server.backend != "postgres":
            raise RuntimeError("explicit isolated PostgreSQL fixture must use PostgreSQL")
        cls.server_dsn = server.dsn
        cls.database_name = "coverage_" + uuid.uuid4().hex
        try:
            with psycopg.connect(cls.server_dsn, autocommit=True, connect_timeout=5) as admin:
                admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(cls.database_name)))
        except Exception:
            raise RuntimeError("authorized isolated PostgreSQL fixture unavailable") from None
        cls.addClassCleanup(cls.remove_database)
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.home = Path(cls.tmp.name)
        config = cls.home / "storage.json"
        config.write_text(json.dumps({"schema": "sulde-storage-v1", "backend": "postgres",
                                     "store_id": cls.database_name,
                                     "dsn": make_conninfo(cls.server_dsn, dbname=cls.database_name)}), encoding="utf-8")
        config.chmod(0o600)
        cls.env = mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(cls.home),
                                              "SULDE_STORAGE_CONFIG": str(config)})
        cls.env.start()
        cls.addClassCleanup(cls.env.stop)
        cls.target = cls.storage.resolve(home=cls.home)
        cls.storage.ensure_pg(cls.target)

    @classmethod
    def remove_database(cls):
        with cls.pg.connect(cls.server_dsn, autocommit=True, connect_timeout=5) as admin:
            admin.execute(cls.pg_sql.SQL("DROP DATABASE {} WITH (FORCE)").format(
                cls.pg_sql.Identifier(cls.database_name)))

    def setUp(self):
        self.store = state.Store(self.home)
        with self.store.write() as c:
            c.execute("DELETE FROM curation.distill_coverage")
            c.execute("DELETE FROM curation.distill_jobs")
            c.execute("DELETE FROM curation.distill_meta")
            c.execute("DELETE FROM memory.mem_entries")

    def add(self, ident, *, project="p", session="codex:s"):
        content = f"confirmed isolated diagnostic observation {ident}"
        row = {"id": ident, "project": project, "session_id": session, "source_host": "codex",
               "role": "assistant", "content": content, "content_hash": hashlib.sha256(content.encode()).hexdigest(),
               "ts": "2026-01-01T00:00:00Z"}
        with self.store.write() as c:
            c.execute("INSERT INTO memory.mem_entries(id,project,session_id,source_host,role,content,content_hash,ts) "
                      "VALUES (%(id)s,%(project)s,%(session_id)s,%(source_host)s,%(role)s,%(content)s,%(content_hash)s,%(ts)s)", row)
        return row

    def test_actual_entry_retains_small_cross_project_tails_and_uses_no_sqlite_fallback(self):
        self.add(3, project="frontend", session="codex:one")
        self.add(91, project="backend", session="codex:two")
        prompts = []
        def provider(_command, prompt):
            prompts.append(prompt)
            return json.dumps(EMPTY)
        with mock.patch.object(sys, "argv", ["auto-distill"]), \
             mock.patch.object(distill, "run_llm", side_effect=provider), \
             mock.patch.object(distill, "annotate", return_value={}):
            self.assertEqual(distill.main(), 0)
            self.assertEqual(distill.main(), 0)
        report = self.store.summary()
        self.assertEqual(report["coverage"], {"processed": 2})
        self.assertEqual((report["scan_id"], report["processed_id"]), (91, 91))
        self.assertTrue(all(("frontend" in p) != ("backend" in p) for p in prompts))
        self.assertFalse((self.home / "memory.db").exists())

    def test_read_only_coverage_status_uses_selected_postgres_queue(self):
        self.store.initialize_cursor(25)
        before = self.store.summary()
        report = distill.coverage_status(self.home)
        self.assertEqual(report["backend"], "postgres")
        self.assertEqual(report["status"], "ready")
        self.assertEqual(report["summary"], before)
        self.assertEqual(self.store.summary(), before)
        self.assertFalse((self.home / "memory.db").exists())

    def test_pg_skip_locked_claims_once_and_stale_owner_cannot_finish(self):
        self.store.enqueue_rows([self.add(1)], scan_to=1)
        barrier = threading.Barrier(2)
        jobs, errors = [], []
        def worker():
            try:
                local = state.Store(self.home)
                barrier.wait(timeout=5)
                jobs.append(local.claim(now=100, lease_seconds=2))
            except Exception as error:
                errors.append(type(error).__name__)
        workers = [threading.Thread(target=worker) for _ in range(2)]
        for worker_thread in workers:
            worker_thread.start()
        for worker_thread in workers:
            worker_thread.join(timeout=10)
        self.assertFalse(errors)
        self.assertTrue(all(not worker_thread.is_alive() for worker_thread in workers))
        self.assertEqual(sum(job is not None for job in jobs), 1)
        old = next(job for job in jobs if job)
        new = self.store.claim(now=103)
        with self.assertRaises(state.StateError):
            self.store.finish(old["work_key"], old["lease_token"], EMPTY, now=104)
        self.store.finish(new["work_key"], new["lease_token"], EMPTY, now=104)
        result = self.store.get(new["work_key"])
        self.assertEqual(result["result"], EMPTY)
        self.assertEqual(result["sources"][0]["id"], 1)

    def test_pg_queue_registration_and_source_conflict_are_atomic(self):
        row = self.add(200)
        self.store.initialize_cursor(0)
        self.store.enqueue_rows([row], scan_to=200, skipped=(1, 199))
        self.assertEqual(self.store.summary()["pending_ranges"], 1)
        self.assertEqual(self.store.summary()["coverage"], {"queued": 1})
        with self.assertRaises(state.StateError):
            self.store.enqueue_rows([self.add(300), {**row, "content": "changed"}], scan_to=300)
        self.assertEqual(self.store.summary()["scan_id"], 200)
        self.assertEqual(sum(self.store.summary()["coverage"].values()), 1)


if __name__ == "__main__":
    unittest.main()
