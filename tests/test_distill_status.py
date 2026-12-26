"""Read-only coverage diagnostics; no model or production data is used."""
from __future__ import annotations

from contextlib import closing, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import venv
from unittest import mock

from tests.test_distill_coverage import EMPTY, ROOT, distill, state


class DistillStatusTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name) / "data"
        env = dict(os.environ)
        for key in ("SULDE_STORAGE_CONFIG", "SULDE_STORAGE_EXPECTED"):
            env.pop(key, None)
        env.update(SULDE_KB_HOME=str(self.home), PYTHONDONTWRITEBYTECODE="1")
        patch = mock.patch.dict(os.environ, env, clear=True)
        patch.start()
        self.addCleanup(patch.stop)

    def database(self):
        self.home.mkdir(exist_ok=True)
        with closing(sqlite3.connect(self.home / "memory.db")) as c:
            c.execute("CREATE TABLE mem_entries(id INTEGER PRIMARY KEY,role TEXT,content TEXT,project TEXT,"
                      "session_id TEXT,source_host TEXT,ts TEXT,content_hash TEXT)")
            c.commit()

    def row(self, ident):
        text = "isolated source"
        row = dict(id=ident, role="assistant", content=text, project="p", session_id="codex:s",
                   source_host="codex", ts="2026-01-01T00:00:00Z",
                   content_hash=hashlib.sha256(text.encode()).hexdigest())
        with closing(sqlite3.connect(self.home / "memory.db")) as c:
            c.execute("INSERT INTO mem_entries VALUES (:id,:role,:content,:project,:session_id,:source_host,:ts,:content_hash)", row)
            c.commit()
        return row

    def snapshot(self):
        if not self.home.exists():
            return None
        return {p.relative_to(self.home).as_posix():
                "directory" if p.is_dir() else hashlib.sha256(p.read_bytes()).hexdigest()
                for p in self.home.rglob("*")}

    def status(self):
        before = self.snapshot()
        output = io.StringIO()
        with mock.patch.object(sys, "argv", ["auto-distill", "--status"]), redirect_stdout(output), \
             mock.patch.object(distill, "run_llm", side_effect=AssertionError("model called")), \
             mock.patch.object(distill, "annotate", side_effect=AssertionError("graph write")), \
             mock.patch.object(distill, "write_state", side_effect=AssertionError("projection write")), \
             mock.patch.object(distill, "append_log", side_effect=AssertionError("log write")), \
             mock.patch.object(distill, "deliver_results", side_effect=AssertionError("delivery")):
            code = distill.main()
        self.assertEqual(self.snapshot(), before)
        return code, json.loads(output.getvalue())

    def test_missing_home_is_unknown_without_creating_it(self):
        code, report = self.status()
        self.assertEqual(code, 0)
        self.assertEqual(report["status"], "uninitialized")
        self.assertIsNone(report["summary"])
        self.assertFalse(self.home.exists())

    def test_legacy_projection_does_not_prove_processed_coverage(self):
        self.database()
        self.row(5)
        (self.home / "distill-state.json").write_text('{"last_id":500}', encoding="utf-8")
        code, report = self.status()
        self.assertEqual(code, 0)
        self.assertEqual(report["status"], "uninitialized")
        self.assertEqual(report["coverage"], "unknown")
        self.assertTrue(report["legacy_projection_present"])
        self.assertIsNone(report["summary"])

    def test_actual_queue_keeps_scan_processed_and_pending_separate(self):
        self.database()
        store = state.Store(self.home)
        store.initialize_cursor(0)
        store.enqueue_rows([self.row(3)], scan_to=3)
        job = store.claim(now=100)
        store.finish(job["work_key"], job["lease_token"], EMPTY, now=101)
        store.enqueue_rows([self.row(7)], scan_to=7)
        (self.home / "distill-state.json").write_bytes(b'{"last_id":broken')
        code, report = self.status()
        self.assertEqual(code, 0)
        self.assertEqual(report["status"], "ready")
        self.assertEqual(report["authority"], "durable_queue")
        summary = report["summary"]
        self.assertEqual((summary["scan_id"], summary["processed_id"]), (7, 3))
        self.assertEqual(summary["coverage"], {"processed": 1, "queued": 1})
        self.assertFalse(summary["tracked_coverage_complete"])

    def test_registered_completion_retains_legacy_unknown_boundary(self):
        self.database()
        state.Store(self.home).initialize_cursor(25)
        code, report = self.status()
        self.assertEqual(code, 0)
        summary = report["summary"]
        self.assertTrue(summary["tracked_coverage_complete"])
        self.assertEqual(summary["legacy_coverage_unknown_through"], 25)
        self.assertIn("registered_sources_only", summary["coverage_scope"])

    def test_partial_schema_is_unavailable_and_is_not_repaired_by_a_read(self):
        self.database()
        with closing(sqlite3.connect(self.home / "memory.db")) as c:
            c.execute("CREATE TABLE distill_meta(key TEXT PRIMARY KEY,value TEXT)")
            c.commit()
        code, report = self.status()
        self.assertEqual(code, 2)
        self.assertEqual(report["status"], "unavailable")
        self.assertEqual(report["coverage"], "unknown")

    def test_corrupt_database_is_retained_and_not_replaced(self):
        self.home.mkdir()
        (self.home / "memory.db").write_bytes(b"not a sqlite database")
        code, report = self.status()
        self.assertEqual(code, 2)
        self.assertEqual(report["status"], "unavailable")

    def test_bad_storage_profile_does_not_fall_back_to_a_local_database(self):
        self.home.mkdir()
        (self.home / "storage.json").write_text('{"backend":"unrecognized"}', encoding="utf-8")
        code, report = self.status()
        self.assertEqual(code, 2)
        self.assertEqual(report["status"], "unavailable")
        self.assertFalse((self.home / "memory.db").exists())

    def test_database_path_that_is_a_directory_is_unavailable(self):
        (self.home / "memory.db").mkdir(parents=True)
        code, report = self.status()
        self.assertEqual(code, 2)
        self.assertEqual(report["status"], "unavailable")

    def test_missing_resolver_never_reports_old_sqlite_as_selected_postgres(self):
        self.database()
        state.Store(self.home).initialize_cursor(25)
        config = {"schema": "sulde-storage-v1", "backend": "postgres", "store_id": "isolated-test",
                  "dsn": "postgresql://127.0.0.1:1/isolated_test"}
        (self.home / "storage.json").write_text(json.dumps(config), encoding="utf-8")
        (self.home / "storage.json").chmod(0o600)
        broken = self.home.parent / "incomplete-runtime"
        shutil.copytree(ROOT / "sulde", broken / "sulde", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        for relative in ("hooks/lib/kb_cli.py", "scripts/kb/auto-distill.py", "scripts/kb/distill_state.py",
                         "scripts/kb/command_template.py", "scripts/kb/llm_diagnostics.py", "scripts/kb/sulde_paths.py"):
            dst = broken / relative
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / relative, dst)
        before = self.snapshot()
        result = subprocess.run([sys.executable, "-B", str(broken / "scripts/kb/auto-distill.py"), "--status"],
                                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["status"], "unavailable")
        self.assertIsNone(report["summary"])

    def test_status_does_not_replay_graph_or_rebuild_candidate_projection(self):
        self.database()
        store = state.Store(self.home)
        store.enqueue_rows([self.row(3)], scan_to=3)
        job = store.claim(now=100)
        store.finish(job["work_key"], job["lease_token"], EMPTY, now=101)
        store.delivery(job["work_key"], graph="unknown")
        code, report = self.status()
        self.assertEqual(code, 0)
        self.assertEqual(report["summary"]["jobs"], {"processed": 1})
        self.assertFalse((self.home / "distill-candidates.md").exists())

    def test_corrupt_queue_metadata_is_not_reported_as_complete(self):
        self.database()
        store = state.Store(self.home)
        store.initialize_cursor(0)
        with store.write() as c:
            c.execute("UPDATE distill_meta SET value='invalid' WHERE key='scan_id'")
        code, report = self.status()
        self.assertEqual(code, 2)
        self.assertEqual(report["status"], "unavailable")
        self.assertIsNone(report["summary"])

    def test_status_rejects_processing_options_before_any_store_access(self):
        with mock.patch.object(sys, "argv", ["auto-distill", "--status", "--backfill", "0", "10"]), \
             mock.patch.object(distill, "coverage_status", side_effect=AssertionError("store accessed")), \
             self.assertRaises(SystemExit) as caught:
            distill.main()
        self.assertEqual(caught.exception.code, 2)
        self.assertFalse(self.home.exists())

    def test_public_cli_really_dispatches_to_read_only_status(self):
        self.database()
        state.Store(self.home).initialize_cursor(25)
        venv.EnvBuilder(with_pip=False).create(self.home / "venv")
        before = self.snapshot()
        result = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/kb/kb-index"),
                                 "mem-distill-status"], capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.snapshot(), before)
        report = json.loads(result.stdout)
        self.assertEqual(report["status"], "ready")
        self.assertEqual(report["summary"]["legacy_coverage_unknown_through"], 25)


if __name__ == "__main__":
    unittest.main()
