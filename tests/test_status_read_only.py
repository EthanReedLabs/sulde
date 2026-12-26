"""Run unchanged CLI/reader assertions on old and candidate source roots."""
from contextlib import closing, redirect_stdout, redirect_stderr
from datetime import datetime, timezone
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(os.environ.get("SULDE_STATUS_TEST_ROOT", Path(__file__).resolve().parents[1]))
SCRIPT = ROOT / "scripts/kb/sulde-status.py"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


STATUS = load("read_only_status", SCRIPT)
GOVERNANCE = load("read_only_governance", ROOT / "scripts/kb/governance-report.py")


def tree_state(root):
    """Ignore read-induced atime, but detect replacement or same-byte writes."""
    state = {}
    for path in [root, *sorted(root.rglob("*"))]:
        stat = path.lstat()
        value = (stat.st_mode, stat.st_ino, stat.st_mtime_ns)
        if path.is_symlink():
            value += (os.readlink(path),)
        elif path.is_file():
            value += (hashlib.sha256(path.read_bytes()).hexdigest(),)
        state[str(path.relative_to(root))] = value
    return state


class StatusReadOnlyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "kb"
        self.home.mkdir()
        key = hashlib.sha256(b"notification\0kb:notify-log.jsonl").hexdigest()
        self.cache = self.home / "projections/event-summary-v1" / f"{key}.json"
        self.source = self.home / "notify-log.jsonl"
        self.source.write_text(json.dumps({
            "ts": "2026-10-20T01:00:00+00:00", "message": "fixture", "cwd": "/fixture",
        }) + "\n", encoding="utf-8")
        self.env = {
            **os.environ, "SULDE_HOME": str(self.root / "runtime"),
            "SULDE_RUNTIME_ROOT": str(self.root / "runtime"),
            "SULDE_KB_HOME": str(self.home), "PYTHONDONTWRITEBYTECODE": "1",
            "SULDE_CLAUDE_PROJECTS_HOME": str(self.root / "projects"),
        }

    def cli(self, *args):
        result = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), *args, "--home", str(self.home)],
            env=self.env, capture_output=True, text=True, encoding="utf-8", errors='replace', timeout=30,
        )
        # The isolated home is deliberately incomplete, not a healthy install.
        self.assertEqual(result.returncode, 1, result.stderr + result.stdout)
        return json.loads(result.stdout)

    def test_default_refresh_normal_control(self):
        before = self.source.read_bytes()
        result = self.cli("--json")
        self.assertTrue(result["statusline_snapshot_published"])
        self.assertTrue(self.cache.is_file())
        self.assertEqual(result["event_rows_total"], 1)
        self.assertEqual(result["event_summary_cache_writes"], {"written": 1})
        self.assertEqual(self.source.read_bytes(), before)

    def test_read_only_missing_cache_creates_nothing(self):
        before = tree_state(self.root)
        result = self.cli("--json", "--read-only")
        self.assertEqual(result["event_rows_total"], 1)
        self.assertFalse(result["statusline_snapshot_published"])
        self.assertEqual(result["event_summary_cache_status"], "full_rebuild")
        self.assertEqual(result["event_summary_rows_replayed"], 1)
        self.assertEqual(tree_state(self.root), before)

    def test_read_only_existing_cache_and_snapshot_are_not_replaced(self):
        self.cli("--json")
        before = tree_state(self.root)
        result = self.cli("--json", "--read-only")
        self.assertEqual(result["event_rows_total"], 1)
        self.assertFalse(result["statusline_snapshot_published"])
        self.assertEqual(result["event_summary_cache_status"], "hit")
        self.assertEqual(result["event_summary_rows_replayed"], 0)
        self.assertEqual(tree_state(self.root), before)

    def test_new_tail_visible_without_refresh_then_explicit_refresh(self):
        self.cli("--json")
        cache_before = self.cache.read_bytes()
        with self.source.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({
                "ts": "2026-10-20T01:01:00+00:00", "message": "second",
            }) + "\n")
        before = tree_state(self.root)
        result = self.cli("--json", "--read-only")
        self.assertEqual(result["event_rows_total"], 2)
        self.assertEqual(tree_state(self.root), before)
        self.cli("--json")
        self.assertNotEqual(self.cache.read_bytes(), cache_before)

    def test_invalid_cache_and_torn_source_remain_observable_not_repaired(self):
        self.cli("--json")
        self.cache.write_text("{invalid cache", encoding="utf-8")
        before = tree_state(self.root)
        result = self.cli("--json", "--read-only")
        self.assertEqual(result["event_rows_total"], 1)
        self.assertEqual(tree_state(self.root), before)
        self.cli("--json")
        json.loads(self.cache.read_bytes())
        original = self.source.read_bytes()
        with self.source.open("a", encoding="utf-8") as stream:
            stream.write('{"ts":')
        before = tree_state(self.root)
        result = self.cli("--json", "--read-only")
        self.assertGreater(result["event_invalid_rows"], 0)
        self.assertFalse(result["event_contract_healthy"])
        self.assertEqual(tree_state(self.root), before)
        self.source.write_bytes(original)
        self.assertTrue(self.cli("--json")["event_contract_healthy"])

    def test_governance_real_child_query_is_read_only(self):
        before = tree_state(self.root)
        with mock.patch.dict(os.environ, self.env):
            result = GOVERNANCE.collect_status(self.home)
        self.assertEqual(result["event_rows_total"], 1)
        self.assertFalse(result["statusline_snapshot_published"])
        self.assertEqual(tree_state(self.root), before)

    def test_governance_child_uses_warm_summary_but_preserves_bad_row_warning(self):
        with self.source.open("ab") as stream:
            stream.write(b"{bad row}\n")
        self.cli("--json")
        before = tree_state(self.root)
        with mock.patch.dict(os.environ, self.env):
            result = GOVERNANCE.collect_status(self.home)
        self.assertEqual(result["event_summary_cache_status"], "hit")
        self.assertEqual(result["event_summary_rows_replayed"], 0)
        self.assertEqual(result["event_invalid_rows"], 1)
        self.assertFalse(result["event_contract_healthy"])
        self.assertEqual(tree_state(self.root), before)

    def test_health_exit_independent_of_requested_publication(self):
        for read_only in (False, True):
            for healthy in (False, True):
                with self.subTest(read_only=read_only, healthy=healthy):
                    value = {
                        "ok": healthy, "warn": not healthy, "kb_home": str(self.home),
                        "missing_sources": [] if healthy else ["kb"],
                        "kb_docs": 1, "kb_edges": 0, "mem_total": 1, "mem_today": 0,
                        "mem_pending_embedding": 0, "harvest_age_seconds": 0,
                        "distill_age_seconds": 0, "life_status": "ready",
                        "scheduler_health": {"status": "ready"},
                        "operational_readiness": {"status": "ready", "readiness_scope": "scheduler"},
                    }
                    argv = ["sulde-status.py", "--json"]
                    if read_only:
                        argv.append("--read-only")
                    with (
                        mock.patch.object(STATUS, "collect", return_value=value),
                        mock.patch.object(sys, "argv", argv),
                        redirect_stdout(io.StringIO()) as output,
                    ):
                        result = STATUS.main()
                    self.assertEqual(result, 0 if healthy else 1)
                    self.assertEqual(
                        json.loads(output.getvalue())["statusline_snapshot_published"],
                        not read_only,
                    )

    def test_read_only_notification_rejected_before_any_effect(self):
        before = tree_state(self.root)
        with (
            mock.patch.object(STATUS, "collect", return_value={
                "ok": False, "warn": True, "missing_sources": ["fixture"],
                "kb_home": str(self.home),
            }) as collect,
            mock.patch.object(STATUS, "notify") as notify,
            mock.patch.object(sys, "argv", ["sulde-status.py", "--notify", "--read-only"]),
            redirect_stderr(io.StringIO()),
        ):
            with self.assertRaises(SystemExit) as raised:
                STATUS.main()
        self.assertEqual(raised.exception.code, 2)
        collect.assert_not_called()
        notify.assert_not_called()
        self.assertEqual(tree_state(self.root), before)

    def test_read_failure_does_not_claim_success_or_write(self):
        before = tree_state(self.root)
        with (
            mock.patch.object(STATUS, "collect", side_effect=OSError("fixture read failure")),
            mock.patch.object(sys, "argv", ["sulde-status.py", "--json", "--read-only"]),
            redirect_stdout(io.StringIO()) as output,
        ):
            self.assertEqual(STATUS.main(), 2)
        self.assertFalse(json.loads(output.getvalue())["ok"])
        self.assertEqual(tree_state(self.root), before)

    def test_source_removed_before_connect_is_not_recreated(self):
        connect = sqlite3.connect
        for reader in (STATUS.read_kb, lambda path: STATUS.read_memory(
                path, datetime.now(timezone.utc))):
            with self.subTest(reader=reader):
                path = self.home / "gone.db"
                with closing(connect(path)) as connection:
                    connection.execute("CREATE TABLE fixture (id INTEGER)")

                def disappear(*args, **kwargs):
                    path.unlink()
                    return connect(*args, **kwargs)

                with mock.patch.object(STATUS.sqlite3, "connect", side_effect=disappear):
                    self.assertIsNone(reader(path))
                self.assertFalse(path.exists(), "read must not recreate a vanished database")

    def test_claude_statusline_isolation_and_explicit_stale_warning_and_doctor(self) -> None:
        # 1. Isolated home without SULDE_CLAUDE_SETTINGS/CLAUDE_CONFIG_DIR => unobserved_isolated_home.
        clean_env = {k: v for k, v in self.env.items() if k not in {"SULDE_CLAUDE_SETTINGS", "CLAUDE_CONFIG_DIR"}}
        clean_env["SULDE_TEST_MODE"] = "1"
        before = tree_state(self.root)
        proc = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "--json", "--read-only", "--home", str(self.home)],
            env=clean_env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        )
        self.assertEqual(proc.returncode, 1, proc.stderr)
        isolated_payload = json.loads(proc.stdout)
        self.assertEqual(isolated_payload["claude_statusline"]["status"], "unobserved_isolated_home")
        self.assertFalse(isolated_payload["claude_statusline"]["needs_attention"])
        self.assertEqual(tree_state(self.root), before)

        # 2. Explicit SULDE_CLAUDE_SETTINGS pointing to stale Sulde path => stale_sulde_path + warning.
        venv_py = self.home / ("venv/Scripts/python.exe" if os.name == "nt" else "venv/bin/python")
        venv_py.parent.mkdir(parents=True)
        venv_py.write_text("placeholder", encoding="utf-8")
        if os.name != "nt":
            venv_py.chmod(0o755)
        launcher = self.home / "bin" / "sulde-statusline.py"
        launcher.parent.mkdir(parents=True)
        launcher.write_text('print("ok")\n', encoding="utf-8")
        settings_file = self.root / "claude" / "settings.json"
        settings_file.parent.mkdir(parents=True)
        stale_target = self.root / "legacy" / "bin" / "sulde-statusline.py"
        settings_file.write_text(
            json.dumps({"statusLine": {"type": "command", "command": f'"{venv_py}" "{stale_target}"'}}),
            encoding="utf-8",
        )
        stale_env = {**clean_env, "SULDE_CLAUDE_SETTINGS": str(settings_file)}
        before_stale = tree_state(self.root)
        stale_proc = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "--json", "--read-only", "--home", str(self.home)],
            env=stale_env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        )
        self.assertEqual(stale_proc.returncode, 1, stale_proc.stderr)
        stale_payload = json.loads(stale_proc.stdout)
        self.assertEqual(stale_payload["claude_statusline"]["status"], "stale_sulde_path")
        self.assertTrue(stale_payload["claude_statusline"]["needs_attention"])
        warnings = STATUS.notification_warnings(stale_payload)
        self.assertTrue(any("Claude Code statusLine 接线异常(stale_sulde_path)" in w for w in warnings), warnings)
        self.assertEqual(tree_state(self.root), before_stale)

        # 3. intent-guardian doctor surfaces claude_statusline & mentions repair in next_action.
        doctor = subprocess.run(
            [sys.executable, "-B", str(ROOT / "scripts/kb/intent-guardian.py"), "doctor", "--home", str(self.home)],
            env=stale_env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        )
        self.assertEqual(doctor.returncode, 0, doctor.stderr)
        doctor_payload = json.loads(doctor.stdout)
        self.assertEqual(doctor_payload["claude_statusline"]["status"], "stale_sulde_path")
        self.assertTrue(doctor_payload["claude_statusline"]["needs_attention"])
        self.assertIn("configure-statusline.py", doctor_payload["next_action"])
        self.assertEqual(tree_state(self.root), before_stale)


class ProjectionReadOnlyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.source = self.home / "notify-log.jsonl"
        self.source.write_text(json.dumps({
            "ts": "2026-10-20T01:00:00+00:00", "message": "first",
        }) + "\n", encoding="utf-8")
        self.observer = sys.modules["event_observer"]
        self.cache = self.observer._projection_cache

    def test_read_only_reuses_valid_prefix_not_full_replay(self):
        self.observer.collect_snapshot(self.home)
        original = self.observer.adapt_notification
        with mock.patch.object(self.observer, "_HOME_EXACT_SOURCES", tuple(
            (relative, kind, mock.Mock(wraps=original) if relative == "notify-log.jsonl" else adapter)
            for relative, kind, adapter in self.observer._HOME_EXACT_SOURCES
        )):
            adapter = next(adapter for relative, _, adapter in self.observer._HOME_EXACT_SOURCES
                           if relative == "notify-log.jsonl")
            with mock.patch.object(self.cache, "write_cache") as writer:
                before = tree_state(self.home)
                hit = self.observer.collect_snapshot(self.home, persist_cache=False)
                self.assertEqual(hit["projectionCache"]["status"], "hit")
                self.assertEqual(hit["projectionCache"]["writeStatus"], "read_only")
                adapter.assert_not_called()
                self.assertEqual(tree_state(self.home), before)
                with self.source.open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps({
                        "ts": "2026-10-20T01:01:00+00:00", "message": "second",
                    }) + "\n")
                before = tree_state(self.home)
                tail = self.observer.collect_snapshot(self.home, persist_cache=False)
                self.assertEqual(tail["projectionCache"]["status"], "tail_replay")
                self.assertEqual([call.args[2] for call in adapter.call_args_list], [2])
                self.assertEqual(tree_state(self.home), before)
                writer.assert_not_called()
        rebuilt = self.observer.collect_snapshot(self.home, use_cache=False)
        for field in ("events", "sources", "sourceRevision"):
            self.assertEqual(tail[field], rebuilt[field])

    def test_read_only_source_error_not_healthy_then_recovers(self):
        self.observer.collect_snapshot(self.home)
        before = tree_state(self.home)
        read_bytes = Path.read_bytes

        def unreadable(path):
            if path == self.source:
                raise PermissionError("fixture source unavailable")
            return read_bytes(path)

        with mock.patch.object(Path, "read_bytes", unreadable):
            failed = self.observer.collect_snapshot(self.home, persist_cache=False)
        self.assertGreater(failed["summary"]["sources_unreadable"], 0)
        self.assertFalse(failed["summary"]["contract_healthy"])
        self.assertEqual(tree_state(self.home), before)
        ready = self.observer.collect_snapshot(self.home, persist_cache=False)
        self.assertTrue(ready["summary"]["contract_healthy"])
        self.assertEqual(tree_state(self.home), before)

    def test_explicit_cache_write_failure_then_refresh_recovery(self):
        before = tree_state(self.home)
        with mock.patch.object(self.cache.tempfile, "mkstemp", side_effect=PermissionError("fixture")):
            failed = self.observer.collect_snapshot(self.home)
        self.assertEqual(failed["projectionCache"]["writeStatus"], "write_failed")
        self.assertTrue(failed["summary"]["contract_healthy"])
        self.assertEqual(failed["summary"]["events_total"], 1)
        # Default refresh may create its directory before the injected write fails.
        self.assertEqual(tree_state(self.home)["notify-log.jsonl"], before["notify-log.jsonl"])
        ready = self.observer.collect_snapshot(self.home)
        self.assertEqual(ready["projectionCache"]["writeStatus"], "written")
        self.assertTrue(self.cache.default_cache_path(self.home).is_file())

    def test_read_only_symlink_cache_never_touches_target(self):
        target = self.home / "target.json"
        target.write_text('{"fixture": true}', encoding="utf-8")
        cache = self.cache.default_cache_path(self.home)
        cache.parent.mkdir()
        cache.symlink_to(target)
        before = tree_state(self.home)
        result = self.observer.collect_snapshot(self.home, persist_cache=False)
        self.assertEqual(result["projectionCache"]["readStatus"], "unsafe_path")
        self.assertEqual(result["summary"]["events_total"], 1)
        self.assertEqual(tree_state(self.home), before)

    def test_database_reads_and_failures_close_the_connection(self):
        connect = sqlite3.connect
        for valid in (True, False):
            for name in ("kb", "memory"):
                with self.subTest(valid=valid, name=name):
                    path = self.home / f"{name}-{valid} #?.db"
                    with closing(connect(path)) as connection:
                        connection.executescript("""
                            CREATE TABLE chunks (doc_id TEXT);
                            INSERT INTO chunks VALUES ('fixture');
                            CREATE TABLE edges (id INTEGER);
                            CREATE TABLE meta (key TEXT, value TEXT);
                            CREATE TABLE mem_entries (
                                id INTEGER PRIMARY KEY, ts TEXT, session_id TEXT, embedded INTEGER);
                            CREATE INDEX mem_entries_pending ON mem_entries (embedded);
                            INSERT INTO mem_entries VALUES (1, '2026-10-20T01:00:00+00:00', 'codex:fixture', 1);
                        """)
                    if not valid:
                        path.write_bytes(b"not a database")
                    opened = []

                    def record(*args, **kwargs):
                        connection = connect(*args, **kwargs)
                        opened.append(connection)
                        return connection

                    before = tree_state(self.home)
                    with mock.patch.object(STATUS.sqlite3, "connect", side_effect=record):
                        result = (STATUS.read_kb(path) if name == "kb" else
                                  STATUS.read_memory(path, datetime.now(timezone.utc)))
                    if valid:
                        self.assertEqual(result["kb_docs" if name == "kb" else "mem_total"], 1)
                    else:
                        self.assertIsNone(result)
                    self.assertEqual(len(opened), 1)
                    with self.assertRaises(sqlite3.ProgrammingError):
                        opened[0].execute("SELECT 1")
                    self.assertEqual(tree_state(self.home), before)


if __name__ == "__main__":
    unittest.main()
