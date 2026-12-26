"""Backend routing controls: no stale SQLite reads under a PostgreSQL profile."""
from __future__ import annotations

from contextlib import closing
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from tests import test_storage_migrate as migration_tests

ROOT, memory, migrate = migration_tests.ROOT, migration_tests.memory, migration_tests.migrate


def load(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class MaintenanceRoutingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.environment = os.environ.copy()
        self.environment.update(SULDE_KB_HOME=str(self.home), PYTHONDONTWRITEBYTECODE="1")
        self.environment.pop("SULDE_STORAGE_CONFIG", None)
        self.database = self.home / "memory.db"
        self.sqlite_file(self.database)
        self.before = self.database.read_bytes()
        config = self.home / "storage.json"
        config.write_text(json.dumps({"schema": "sulde-storage-v1", "backend": "postgres", "store_id": "isolated-routing",
                                      "dsn": "host=invalid.invalid dbname=fixture password=not-a-real-secret"}))
        config.chmod(0o600)

    def sqlite_file(self, path):
        with closing(sqlite3.connect(path)) as c:
            memory.create_schema(c)
            c.execute("INSERT INTO mem_entries(project,session_id,source_host,role,content,content_hash,ts) "
                      "VALUES ('fixture','codex:s','codex','assistant','public fixture observation','fixture-sha','2026-01-01T00:00:00Z')")
            c.commit()

    def cli(self, script, *arguments):
        completed = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/kb" / script), *map(str, arguments)],
                                   env=self.environment, capture_output=True, text=True, errors='replace', encoding="utf-8", timeout=20)
        self.assertNotIn("not-a-real-secret", completed.stdout + completed.stderr)
        return completed

    def test_manual_default_entries_report_unsupported_before_touching_old_files(self):
        invocations = [
            ("mem-secret-scan.py", ["--json"]),
            ("migrate-session-identity.py", []),
            ("memory_home_reconcile.py", ["plan", "--source", self.database, "--destination", self.home / "absent.db"]),
        ]
        for script, args in invocations:
            with self.subTest(script=script):
                completed = self.cli(script, *args)
                self.assertEqual(completed.returncode, 2, completed.stderr)
                self.assertEqual(json.loads(completed.stdout)["status"], "unsupported_for_backend")
                self.assertEqual(self.database.read_bytes(), self.before)
        self.assertFalse((self.home / "absent.db").exists())

    def test_sync_unconfigured_or_empty_allowlist_skips_without_git_or_database_use(self):
        for config in (None, {"repo_path": "not-opened", "device_id": "fixture", "sync_projects": {}, "encrypt": False}):
            if config is not None:
                (self.home / "mem-sync.json").write_text(json.dumps(config))
            completed = self.cli("mem-sync.py", "export", "--scheduled")
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(json.loads(completed.stdout)["status"], "skipped")
        self.assertEqual(self.database.read_bytes(), self.before)
        self.assertFalse((self.home / "mem-sync-state.json").exists())

    def test_configured_pg_sync_is_explicitly_unsupported_without_legacy_fallback(self):
        (self.home / "mem-sync.json").write_text(json.dumps({"repo_path": "not-opened", "device_id": "fixture", "encrypt": False,
            "sync_projects": {"fixture": {"project_id": "fixture"}}}))
        completed = self.cli("mem-sync.py", "import", "--scheduled")
        self.assertEqual(completed.returncode, 2, completed.stderr)
        self.assertEqual(json.loads(completed.stdout)["status"], "unsupported_for_backend")
        self.assertEqual(self.database.read_bytes(), self.before)

    def test_explicit_legacy_sqlite_secret_scan_and_identity_paths_still_work(self):
        completed = self.cli("mem-secret-scan.py", "--db", self.database, "--json")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertTrue(json.loads(completed.stdout)["clean"])
        completed = self.cli("migrate-session-identity.py", "--db", self.database,
                             "--codex-sessions-root", self.home / "no-codex", "--claude-projects-root", self.home / "no-claude")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(completed.stdout)["entries"], 1)
        self.assertEqual(self.database.read_bytes(), self.before)

    def test_home_reconcile_requires_explicit_legacy_scope_under_pg(self):
        other = self.home / "other.db"
        self.sqlite_file(other)
        completed = self.cli("memory_home_reconcile.py", "plan", "--legacy-sqlite", "--source", self.database, "--destination", other)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(completed.stdout)["scope"], "explicit_legacy_sqlite_files_only")
        self.assertFalse(json.loads(completed.stdout)["active_postgres_changed"])

    def test_pg_backup_failure_preserves_old_complete_backup_and_does_not_fallback(self):
        backup = load("maintenance_backup", "scripts/kb/mem-backup.py")
        old = self.home / "backups/postgres-20260101-aaaaaaaaaaaa"
        old.mkdir(parents=True)
        (old / "sealed.json").write_text("preserved")
        old_bytes = (old / "sealed.json").read_bytes()
        target = SimpleNamespace(backend="postgres", store_id="isolated-routing")
        migrate_stub = SimpleNamespace(
            backup_postgres=mock.Mock(side_effect=OSError("injected snapshot failure")),
            verify_postgres_backup=mock.Mock(),
        )
        with mock.patch.object(backup._storage_routing, "resolve", return_value=target), \
             mock.patch.object(backup, "_load_runtime_module", return_value=migrate_stub), \
             mock.patch.object(backup.sqlite3, "connect", side_effect=AssertionError("stale SQLite fallback")):
            with self.assertRaises(backup.BackupError):
                backup.create_backup(self.home, "20261115", 1)
        self.assertEqual((old / "sealed.json").read_bytes(), old_bytes)
        self.assertEqual(self.database.read_bytes(), self.before)

    def test_sqlite_backup_keeps_its_existing_format(self):
        (self.home / "storage.json").unlink()
        completed = self.cli("mem-backup.py", "--date", "20261115", "--keep", "2")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        copy = self.home / "backups/memory-20261115.db"
        with closing(sqlite3.connect(copy)) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM mem_entries").fetchone()[0], 1)
        self.assertEqual(self.database.read_bytes(), self.before)


@unittest.skipUnless(os.environ.get("SULDE_TEST_PG_CONFIG"), "explicit isolated PostgreSQL fixture required")
class PGBackupConsumerTests(unittest.TestCase):
    setUp = migration_tests.RealMigrationTests.setUp
    new_target = migration_tests.RealMigrationTests.new_target
    snapshot = migration_tests.RealMigrationTests.snapshot

    def test_actual_scheduled_backup_uses_selected_pg_and_readbacks_sealed_rows(self):
        self.snapshot()
        migrate.migrate(self.root / "snapshot", self.target, run_id="maintenance-run")
        env = os.environ.copy()
        env.update(SULDE_KB_HOME=str(self.target.home), SULDE_STORAGE_CONFIG=str(self.target.home / "storage.json"), PYTHONDONTWRITEBYTECODE="1")
        completed = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/kb/mem-backup.py"), "--date", "20261115"],
                                   env=env, capture_output=True, text=True, errors='replace', encoding="utf-8", timeout=20)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("backend=postgres", completed.stdout)
        bundles = list((self.target.home / "backups").glob("postgres-*"))
        self.assertEqual(len(bundles), 1)
        verified = migrate.verify_postgres_backup(bundles[0])
        self.assertEqual(verified["counts"]["memory.mem_entries"], 2)
        self.assertFalse(verified["restore_verified"])
        self.assertFalse((self.target.home / "memory.db").exists())


if __name__ == "__main__":
    unittest.main()
