"""Explicit PG-only diagnostics, plus no-fallback boundaries without a server."""
from __future__ import annotations

from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from tests import test_distill_postgres as pg_fixtures

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/kb"))


def load(name, relative):
    spec = importlib.util.spec_from_file_location("pg_consumer_" + name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


STATUS = load("status", "scripts/kb/sulde-status.py")
HEARTBEAT = load("heartbeat", "scripts/kb/heartbeat.py")
GRAPH = load("graph", "scripts/kb/graph-audit.py")
BRIEF = load("brief", "hooks/lib/session_brief.py")
GOVERNANCE = load("governance", "scripts/kb/governance-report.py")


class ConfiguredFailureTests(unittest.TestCase):
    def test_invalid_explicit_configuration_does_not_use_old_sqlite_or_mutate_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            config = home / "storage.json"
            config.write_text('{"schema":"broken","dsn":"private-secret"}', encoding="utf-8")
            (home / "memory.db").write_bytes(b"old-data-must-not-be-consulted")
            (home / "kb.db").write_bytes(b"old-index-must-not-be-consulted")
            before = {path.name: path.read_bytes() for path in home.iterdir()}
            with mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(home), "SULDE_STORAGE_CONFIG": str(config)}), \
                 mock.patch("sqlite3.connect", side_effect=AssertionError("no fallback")):
                self.assertIsNone(STATUS.read_kb(home / "kb.db"))
                self.assertIsNone(STATUS.read_memory(home / "memory.db", datetime.now(timezone.utc)))
                increment = HEARTBEAT.database_increment(home / "memory.db", None)
                self.assertEqual(increment["status"], "unavailable")
                self.assertEqual(increment["storage_backend"], "configured_unavailable")
                self.assertIsNone(increment["total_entries"])
                self.assertNotIn("private-secret", json.dumps(increment))
                self.assertEqual(BRIEF._memory(home), ("", "", []))
                with self.assertRaises(GRAPH.AuditError):
                    GRAPH.load_edges(home / "memory.db")
                with self.assertRaises(GOVERNANCE.GovernanceError):
                    GOVERNANCE.collect_edges(home / "memory.db", datetime.now(timezone.utc))
            self.assertEqual(before, {path.name: path.read_bytes() for path in home.iterdir()})

    def test_configured_pg_read_failure_is_unknown_not_empty_sqlite_success(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            (home / "storage.json").write_text("{}", encoding="utf-8")
            target = SimpleNamespace(backend="postgres", store_id="fixture-store",
                                     database=lambda *_: "postgres:fixture-store:memory")
            def unavailable(*_args, **_kwargs):
                raise ConnectionError("private provider detail")
            functions = {"target_for": lambda _: target, "knowledge": unavailable,
                         "memory": unavailable, "increment": unavailable,
                         "brief": unavailable, "graph_edges": unavailable}
            observer = SimpleNamespace(**functions)
            with mock.patch("sqlite3.connect", side_effect=AssertionError("no fallback")), \
                 mock.patch.object(STATUS, "configured_observer", return_value=(observer, target)), \
                 mock.patch.object(BRIEF, "_pg_observer", return_value=observer), \
                 mock.patch.object(GRAPH, "graph_observer", return_value=(observer, target)), \
                 mock.patch.object(HEARTBEAT, "_load_runtime_module", return_value=observer), \
                 mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(home)}):
                self.assertIsNone(STATUS.read_kb(home / "kb.db"))
                self.assertIsNone(STATUS.read_memory(home / "memory.db", datetime.now(timezone.utc)))
                increment = HEARTBEAT.database_increment(home / "memory.db", None)
                self.assertEqual(increment["storage_backend"], "postgres")
                self.assertEqual(increment["storage_store_id"], "fixture-store")
                self.assertIsNone(increment["total_entries"])
                self.assertNotIn("private provider detail", json.dumps(increment))
                self.assertEqual(BRIEF._memory(home), ("", "", []))
                with self.assertRaises(GRAPH.AuditError):
                    GRAPH.load_edges(home / "memory.db")
                with self.assertRaises(GOVERNANCE.GovernanceError):
                    GOVERNANCE.collect_edges(home / "memory.db", datetime.now(timezone.utc))


@unittest.skipUnless(os.environ.get("SULDE_TEST_PG_CONFIG"), "explicit isolated PostgreSQL fixture required")
class PostgresConsumerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pg_fixtures.PostgresCoverageTests.setUpClass.__func__(cls)
        cls.project = cls.home / "business-project"
        cls.project.mkdir()
        cls.now = datetime.now(timezone.utc)
        cls.text = "Observed local consumer result is retained as a session statement."
        with closing(cls.storage.connect_pg(cls.target)) as connection, connection.transaction():
            row = connection.execute("INSERT INTO memory.mem_entries(project,session_id,source_host,role,content,content_hash,ts) "
                                     "VALUES (%s,'codex:one','codex','assistant',%s,%s,%s) RETURNING id",
                                     (str(cls.project.resolve()), cls.text, hashlib.sha256(cls.text.encode()).hexdigest(), cls.now.isoformat())).fetchone()
            connection.execute("INSERT INTO memory.mem_entries(project,session_id,source_host,role,content,content_hash,ts) "
                               "VALUES ('other','claude:two','claude','user','project constraint','constraint',%s)",
                               ((cls.now - timedelta(days=3)).isoformat(),))
            connection.execute("INSERT INTO memory.mem_edges(src,rel,dst,entry_id,extracted_by,confidence,ts) "
                               "VALUES ('consumer','reads','producer',%s,'codex',0.9,%s)", (row["id"], cls.now.isoformat()))

    @classmethod
    def remove_database(cls):
        pg_fixtures.PostgresCoverageTests.remove_database.__func__(cls)

    def test_status_and_heartbeat_read_pg_without_memory_or_kb_files(self):
        self.assertFalse((self.home / "memory.db").exists())
        self.assertFalse((self.home / "kb.db").exists())
        before = {str(path.relative_to(self.home)): path.read_bytes() for path in self.home.rglob("*") if path.is_file()}
        with mock.patch("sqlite3.connect", side_effect=AssertionError("configured PG must not consult SQLite")):
            kb = STATUS.read_kb(self.home / "kb.db")
            memory = STATUS.read_memory(self.home / "memory.db", self.now)
            increment = HEARTBEAT.database_increment(self.home / "memory.db", (self.now - timedelta(hours=1)).isoformat())
            coverage = GOVERNANCE.collect_edges(self.home / "memory.db", self.now + timedelta(seconds=1))
        status = STATUS.collect(read_only=True)
        self.assertEqual(kb["kb_docs"], 0)
        self.assertEqual((memory["mem_total"], memory["mem_today"], memory["mem_pending_embedding"]), (2, 1, 2))
        self.assertEqual((memory["mem_codex"], memory["mem_claude"]), (1, 1))
        self.assertEqual((increment["mem_entries"]["count"], increment["total_entries"]), (1, 2))
        self.assertEqual(increment["mem_edges"]["count"], 1)
        self.assertEqual(coverage["total_7d"], 1)
        self.assertEqual(coverage["source"]["table"], "memory.mem_edges")
        self.assertTrue(coverage["source"]["path"].startswith("postgres:"))
        self.assertTrue(GOVERNANCE.valid_coverage_observation(coverage))
        self.assertEqual(status["storage_backend"], "postgres")
        self.assertEqual(status["storage_store_id"], self.target.store_id)
        self.assertNotIn("memory", status["missing_sources"])
        self.assertTrue(status["memory_locator"].startswith("postgres:"))
        after = {str(path.relative_to(self.home)): path.read_bytes() for path in self.home.rglob("*") if path.is_file()}
        self.assertEqual(before, after)

    def test_brief_and_graph_dry_run_use_real_pg_sources_without_model_or_write(self):
        sourced, shared = GRAPH.load_edges(self.home / "memory.db")
        self.assertEqual((len(sourced), len(shared)), (1, 0))
        self.assertEqual(sourced[0].content, self.text)
        with mock.patch.object(BRIEF, "_fleet_stalled", return_value=0):
            brief = BRIEF.build(self.project)
        self.assertIn(self.text, brief)
        self.assertIn("store:postgres:" + self.target.store_id, brief)
        output = io.StringIO()
        with mock.patch.object(sys, "argv", ["graph-audit", "--dry-run", "--all"]), \
             mock.patch.object(GRAPH, "run_llm", side_effect=AssertionError("read-only observer must not invoke model")), \
             redirect_stdout(output):
            self.assertEqual(GRAPH.main(), 0)
        self.assertIn("storage=postgres", output.getvalue())
        self.assertIn(self.target.store_id, output.getvalue())
        self.assertFalse((self.home / "governance").exists())


if __name__ == "__main__":
    unittest.main()
