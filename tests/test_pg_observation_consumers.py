"""Selected-target fleet routing and explicit unavailable legacy diagnostics."""
from __future__ import annotations

from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import runpy
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
FLEET = runpy.run_path(str(ROOT / "scripts/kb/fleet.py"))


class FleetRoutingTests(unittest.TestCase):
    def test_missing_memory_is_unknown_instead_of_zero_sessions(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "memory.db"
            activity = FLEET["_session_activity"](path, datetime.now(timezone.utc))
            self.assertIsNone(activity)
            status = FLEET["_activity_for"](Path("p"), activity)
            self.assertIsNone(status["sessions_24h"])
            self.assertEqual(status["memory_activity"], "unavailable")
            self.assertFalse(path.exists())

    def test_sqlite_normal_control_still_reports_observed_sessions(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "memory.db"
            with sqlite3.connect(path) as db:
                db.executescript("CREATE TABLE mem_entries(project,session_id,ts); INSERT INTO mem_entries VALUES('p','s','2026-11-15T09:00:00Z');")
            activity = FLEET["_session_activity"](path, datetime(2026,11,15,12,tzinfo=timezone.utc))
            self.assertEqual(activity["p"]["sessions_24h"], 1)
            self.assertEqual(FLEET["_activity_for"](Path("q"), activity)["sessions_24h"], 0)

    def test_configured_pg_failure_never_reads_old_sqlite_or_invents_zero(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "memory.db"
            path.write_text("retired SQLite must not be opened")
            runtime = FLEET["_session_activity"].__globals__["storage"]
            with mock.patch.object(runtime, "resolve", return_value=SimpleNamespace(backend="postgres")), \
                 mock.patch.object(runtime, "connect_pg", side_effect=RuntimeError("fixture unavailable")), \
                 mock.patch.object(sqlite3, "connect", side_effect=AssertionError("SQLite fallback")), \
                 mock.patch.object(sys, "stderr", io.StringIO()) as diagnostic:
                activity = FLEET["_session_activity"](path, datetime.now(timezone.utc))
            self.assertIsNone(activity)
            self.assertIn("no fallback", diagnostic.getvalue())
            self.assertEqual(path.read_text(), "retired SQLite must not be opened")


class DedupTargetTests(unittest.TestCase):
    def test_actual_pg_dry_run_declares_unsupported_without_opening_retired_sqlite(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            retired = home / "kb.db"
            retired.write_text("legacy contents must remain unchanged")
            config = home / "storage.json"
            config.write_text(json.dumps({"schema":"sulde-storage-v1", "backend":"postgres", "store_id":"test-pg",
                                          "dsn_env":"TEST_DEDUP_PG_DSN"}))
            env = {**os.environ, "SULDE_KB_HOME":str(home), "SULDE_STORAGE_CONFIG":str(config),
                   "TEST_DEDUP_PG_DSN":"host=invalid dbname=fixture", "PYTHONDONTWRITEBYTECODE":"1"}
            result = subprocess.run([sys.executable,"-B",str(ROOT / "scripts/kb/kb-dedup.py"),"--dry-run"],
                                    env=env, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=10)
            self.assertEqual(result.returncode, 2)
            self.assertIn("unsupported_for_backend", result.stderr)
            self.assertNotIn("not a database", result.stderr)
            self.assertEqual(retired.read_text(), "legacy contents must remain unchanged")
            self.assertFalse((home / "distill-candidates.md").exists())


if __name__ == "__main__":
    unittest.main()
