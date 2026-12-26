from contextlib import closing
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/kb"))
import observer_runner as runner


class ObserverRunnerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.log = self.root / "new-logs/observer.log"

    def test_rotation_reopens_unique_fd_and_external_old_handle_stays_with_archive(self):
        writer = runner.Writer(self.log, max_bytes=8, max_age=86400)
        self.addCleanup(writer.close)
        writer.write(b"old-data")
        old = os.open(self.log, os.O_APPEND | os.O_WRONLY)
        self.addCleanup(os.close, old)
        original_inode = os.fstat(old).st_ino
        writer.write(b"new-data")
        archive = next(self.log.parent.glob("observer.log.*.log"))
        self.assertEqual(archive.stat().st_ino, original_inode)
        self.assertNotEqual(os.fstat(writer.fd).st_ino, original_inode)
        os.write(old, b"+external")
        self.assertEqual(archive.read_bytes(), b"old-data+external")
        self.assertEqual(self.log.read_bytes(), b"new-data")
        # A child never receives either fd; it writes only to owned pipes.
        self.assertFalse(os.get_inheritable(writer.fd))

    def test_age_rotation_and_retention_exhaustion_keep_existing_archives(self):
        writer = runner.Writer(self.log, max_bytes=8, max_age=1, max_archives=1)
        self.addCleanup(writer.close)
        writer.write(b"before")
        writer.created = time.time() - 2
        writer.write(b"after")
        archive = next(self.log.parent.glob("observer.log.*.log"))
        self.assertEqual(archive.read_bytes(), b"before")
        writer.write(b"123")
        with self.assertRaises(runner.LogFailure) as caught:
            writer.write(b"x")
        self.assertEqual(caught.exception.stage, "retention_budget_exceeded")
        self.assertEqual(archive.read_bytes(), b"before")
        self.assertEqual(self.log.read_bytes(), b"after123")

    def test_age_survives_short_lived_writer_reopens(self):
        started = time.time()
        for index in range(6):
            if self.log.exists():
                os.utime(self.log, (started + (index - 1) * 6,) * 2)
            with mock.patch.object(runner.time, "time", return_value=started + index * 6):
                writer = runner.Writer(self.log, max_bytes=1024, max_age=10)
                try:
                    writer.write(b"x")
                finally:
                    writer.close()
        archives = list(self.log.parent.glob("observer.log.*.log"))
        self.assertGreaterEqual(len(archives), 2)
        self.assertEqual(sum(p.stat().st_size for p in [self.log, *archives]), 6)

    def test_corrupt_age_metadata_preserves_log_and_consumer_still_runs(self):
        writer = runner.Writer(self.log)
        writer.write(b"preserved")
        writer.close()
        metadata = self.log.with_name(self.log.name + ".age.json")
        metadata.write_text("{incomplete", encoding="utf-8")
        result = runner.run([sys.executable, "-B", "-c", "print('consumer completed')"], log=self.log)
        self.assertEqual(result["child_returncode"], 0)
        self.assertEqual(self.log.read_bytes(), b"preserved")
        self.assertEqual(metadata.read_text(), "{incomplete")
        self.assertIn("log_age_state_unavailable", {r["stage"] for r in result["diagnostics"]})

    def test_rename_and_reopen_failure_preserve_bytes_and_classify_stage(self):
        for stage in ("rename", "open"):
            with self.subTest(stage=stage):
                path = self.root / stage / "observer.log"
                writer = runner.Writer(path, max_bytes=8)
                writer.write(b"evidence")
                original_open = runner.os.open
                def fail_open(*args, **kwargs):
                    if Path(args[0]) == path:
                        raise OSError("fixture disk full")
                    return original_open(*args, **kwargs)
                patch = mock.patch.object(runner.os, "rename", side_effect=OSError("fixture rename failure")) if stage == "rename" else \
                    mock.patch.object(runner.os, "open", side_effect=fail_open)
                with patch, self.assertRaises(runner.LogFailure) as caught:
                    writer.write(b"next")
                self.assertEqual(caught.exception.stage, "log_rename_failed" if stage == "rename" else "log_open_failed")
                self.assertEqual(writer.fd, -1)
                retained = path if stage == "rename" else next(path.parent.glob("observer.log.*.log"))
                self.assertEqual(retained.read_bytes(), b"evidence")

    def test_concurrent_stdout_stderr_and_nonzero_are_preserved_with_bounded_capture(self):
        code = "import os,threading; ts=[threading.Thread(target=lambda fd=fd: [os.write(fd,b'x'*256) for _ in range(40)]) for fd in (1,2)]; [t.start() for t in ts]; [t.join() for t in ts]; raise SystemExit(7)"
        result = runner.run([sys.executable, "-B", "-c", code], log=self.log,
                            max_bytes=1024, max_archives=2, max_output_bytes=5000)
        self.assertEqual(result["child_returncode"], 7)
        self.assertEqual(result["observed_bytes"], 20480)
        self.assertEqual(result["written_bytes"], 3072)
        self.assertEqual(result["discarded_bytes"], 17408)
        self.assertEqual(len(list(self.log.parent.glob("observer.log.*.log"))), 2)
        self.assertIn("retention_budget_exceeded", {item["stage"] for item in result["diagnostics"]})
        self.assertFalse(result["deletion_performed"])

    def test_logging_failure_does_not_prevent_child_and_timeout_releases_owned_child(self):
        output = self.root / "child-proof"
        with mock.patch.object(runner.os, "write", side_effect=OSError("fixture disk failure")):
            result = runner.run([sys.executable, "-B", "-c", f"from pathlib import Path; Path({str(output)!r}).write_text('done'); print('log')"], log=self.log)
        self.assertEqual(result["child_returncode"], 0)
        self.assertEqual(output.read_text(), "done")
        self.assertIn("log_write_failed", {item["stage"] for item in result["diagnostics"]})
        pid = self.root / "pid"
        timed = runner.run([sys.executable, "-B", "-c", f"import os,time; from pathlib import Path; Path({str(pid)!r}).write_text(str(os.getpid())); time.sleep(30)"], log=self.log, timeout=.2)
        self.assertTrue(timed["timed_out"])
        with self.assertRaises(ProcessLookupError):
            os.kill(int(pid.read_text()), 0)

    def test_cli_aggregate_chain_and_legacy_dry_run_preserve_old_log_and_ledger(self):
        legacy = self.root / "legacy.log"
        legacy.write_bytes(b"old-log-preserved")
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
        argv = [sys.executable, "-B", str(ROOT / "scripts/kb/observer_runner.py"),
                "--log", str(self.log), "--legacy-log", str(legacy)]
        dry = subprocess.run([*argv, "--dry-run"], capture_output=True, text=True, env=env, encoding="utf-8", errors="replace")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertFalse(self.log.exists())
        self.assertEqual(json.loads(dry.stdout)["legacy"]["bytes"], len(legacy.read_bytes()))
        home = self.root / "kb"
        home.mkdir()
        # Exercise the actual aggregate entry through the scheduled wrapper.
        import life_health
        recorder = life_health.observer()
        event = recorder.facts(hook="fixture", stage="runtime", payload={"call_id": "runner"}, code=1, kind="nonzero_exit")
        recorder.record(event, home)
        command = subprocess.run([*argv, "--", sys.executable, "-B", str(ROOT / "scripts/kb/life-health.py"),
                                  "--home", str(home), "--aggregate"], capture_output=True, text=True, env=env, encoding="utf-8", errors="replace")
        self.assertEqual(command.returncode, 0, command.stderr)
        result = json.loads(command.stdout)
        self.assertEqual(result["child_returncode"], 0)
        self.assertLess(result["written_bytes"], 4000)
        self.assertEqual(legacy.read_bytes(), b"old-log-preserved")
        with closing(sqlite3.connect(home / "life/problems/ledger.sqlite3")) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM processed").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT count(*) FROM history").fetchone()[0], 1)
        failed = subprocess.run([*argv, "--", sys.executable, "-B", "-c", "raise SystemExit(9)"], capture_output=True, text=True, env=env, encoding="utf-8", errors="replace")
        self.assertEqual(failed.returncode, 9)
        self.assertEqual(json.loads(failed.stdout)["child_returncode"], 9)

    def test_cli_unavailable_log_lock_still_runs_owned_consumer(self):
        unavailable = self.root / "parent-is-a-file"
        unavailable.write_text("preserve")
        proof = self.root / "child-ran"
        result = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/kb/observer_runner.py"),
            "--log", str(unavailable / "observer.log"), "--", sys.executable, "-B", "-c",
            f"from pathlib import Path; Path({str(proof)!r}).write_text('done')"],
            capture_output=True, text=True, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}, encoding="utf-8", errors="replace")
        self.assertEqual(proof.read_text(), "done")
        self.assertEqual(json.loads(result.stdout)["child_returncode"], 0)
        self.assertIn("log_lock_unavailable", {row["stage"] for row in json.loads(result.stdout)["diagnostics"]})
        self.assertEqual(unavailable.read_text(), "preserve")

    def test_cli_bounded_last_result_and_failed_publication_keep_child_result(self):
        result_file = self.log.parent / "last.json"
        argv = [sys.executable, "-B", str(ROOT / "scripts/kb/observer_runner.py"),
                "--log", str(self.log), "--result-file", str(result_file)]
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
        dry = subprocess.run([*argv, "--dry-run"], capture_output=True, text=True, env=env, encoding="utf-8", errors="replace")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertFalse(result_file.parent.exists())
        def run_child():
            return subprocess.run([*argv, "--", sys.executable, "-B", "-c", "print('done')"],
                                  capture_output=True, text=True, env=env, encoding="utf-8", errors="replace")
        normal = run_child()
        self.assertEqual(normal.returncode, 0, normal.stderr)
        state = json.loads(result_file.read_text())
        self.assertEqual(state["child_returncode"], 0)
        self.assertLess(result_file.stat().st_size, 16384)
        preserved = self.root / "preserved.json"
        preserved.write_bytes(result_file.read_bytes())
        result_file.unlink()
        result_file.symlink_to(preserved)
        failed = run_child()
        self.assertEqual(failed.returncode, 1)
        output = json.loads(failed.stdout)
        self.assertEqual(output["child_returncode"], 0)
        self.assertIn("result_snapshot_unavailable", {r["stage"] for r in output["diagnostics"]})
        self.assertEqual(json.loads(preserved.read_text()), state)


if __name__ == "__main__":
    unittest.main()
