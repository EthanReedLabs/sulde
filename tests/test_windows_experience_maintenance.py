"""Real native observation-store I/O, not an approval or task service."""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.name == "nt", "native Windows experience store")
class WindowsExperienceMaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(sys, "path", [str(ROOT / "scripts/kb"), *sys.path]))
        path = ROOT / "scripts/kb/experience_maintenance.py"
        spec = importlib.util.spec_from_file_location("windows_experience_maintenance_test", path)
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()

    def test_native_object_publish_is_exact_exclusive_and_explicitly_replaceable(self):
        parent = self.module.directory(self.home, "experience/inbox", create=True)
        path = parent / "fixture.json"
        value = {"body": "中文\r\nbody\n", "authorizing": False}
        self.module.write_object(path, value, exclusive=True)
        self.assertEqual(path.read_bytes(), self.module.canonical(value))
        self.assertEqual(self.module.read_object(path), value)
        with self.assertRaises(FileExistsError):
            self.module.write_object(path, {"wrong": "replacement"}, exclusive=True)
        self.assertEqual(self.module.read_object(path), value)
        replacement = {"body": "explicit replacement"}
        self.module.write_object(path, replacement)
        self.assertEqual(self.module.read_object(path), replacement)

    def test_duplicate_after_flush_failure_must_resync_before_acknowledgment(self):
        path = self.module.directory(self.home, "experience/inbox", create=True) / "fixture.json"
        value = {"observation": "only"}
        native = self.module._windows_store()
        with mock.patch.object(native["Directory"], "flush", side_effect=OSError("fixture flush failure")):
            with self.assertRaisesRegex(OSError, "fixture flush failure"):
                self.module.write_object(path, value, exclusive=True)
            self.assertEqual(path.read_bytes(), self.module.canonical(value))
            with self.assertRaisesRegex(OSError, "fixture flush failure"):
                self.module.write_object(path, value, exclusive=True)
        with mock.patch.object(native["Directory"], "flush", autospec=True,
                               side_effect=native["Directory"].flush) as flush:
            with self.assertRaises(FileExistsError):
                self.module.write_object(path, value, exclusive=True)
        self.assertEqual(flush.call_count, 1)
        self.assertEqual(self.module.read_object(path), value)

    def test_private_read_refuses_broad_acl_without_repair(self):
        from tests.windows_acl_fixture import set_dacl
        path = self.module.directory(self.home, "experience/inbox", create=True) / "fixture.json"
        self.module.write_object(path, {"observation": "only"}, exclusive=True)
        native = self.module._windows_store()
        set_dacl(path, f'D:P(A;;FA;;;{native["current_sid"]()})(A;;FR;;;WD)')
        original = path.read_bytes()
        for _ in range(2):
            with self.assertRaises(PermissionError):
                self.module.read_object(path)
        self.assertEqual(path.read_bytes(), original)

    def test_private_read_detects_in_place_content_drift(self):
        path = self.module.directory(self.home, "experience/inbox", create=True) / "fixture.json"
        self.module.write_object(path, {"observation": "old"}, exclusive=True)
        original = os.read
        changed = False
        def mutate(descriptor, count):
            nonlocal changed
            raw = original(descriptor, count)
            if raw and not changed:
                changed = True
                path.write_bytes(b'{"observation":"longer new value"}')
            return raw
        with mock.patch.object(os, "read", side_effect=mutate):
            with self.assertRaisesRegex(ValueError, "changed"):
                self.module.read_object(path)
        self.assertTrue(changed)

    def test_native_fairness_touch_preserves_terminal_bytes_when_merge_fails(self):
        queued = self.module.record_run_retrospective(self.home,
            task_id="fixture-task", run_id="fixture-run", project_id="fixture-project",
            session_id="fixture-session", task_instance_id="fixture-instance",
            occurred_at="2026-09-01T00:00:00Z", status="success", returncode=0,
            stop_reason="completed", report_passed=True, quiescent=True,
            findings_count=0, open_effects=0, evidence_sha256={"terminal": "a" * 64})
        self.assertEqual(queued["status"], "queued", queued)
        path, = (self.home / "experience/inbox").glob("*.json")
        original = path.read_bytes()
        os.utime(path, (1, 1))
        experience = self.module.component("agent-experience")
        with mock.patch.dict(experience, {"record_many": mock.Mock(side_effect=OSError("fixture merge failure"))}):
            result = self.module.maintenance(self.home, apply=True, now="2026-09-01T01:00:00Z")
        self.assertEqual(result["status"], "degraded", result)
        self.assertEqual(result["diagnostics"], ["maintenance_OSError"], result)
        self.assertEqual(result["merged"], 0, result)
        self.assertGreater(path.stat().st_mtime_ns, 1_000_000_000)
        self.assertEqual(path.read_bytes(), original)
        row = self.module.validate_envelope(self.module.read_object(path))
        self.assertEqual(row["occurred_at"], "2026-09-01T00:00:00Z")

    def test_native_touch_refuses_untrusted_acl_without_modification(self):
        from tests.windows_acl_fixture import set_dacl
        path = self.module.directory(self.home, "experience/inbox", create=True) / "fixture.json"
        self.module.write_object(path, {"observation": "only"}, exclusive=True)
        native = self.module._windows_store()
        set_dacl(path, f'D:P(A;;FA;;;{native["current_sid"]()})(A;;FR;;;WD)')
        before = path.stat().st_mtime_ns, path.read_bytes()
        for _ in range(2):
            with self.assertRaises(PermissionError):
                self.module._touch_inbox(path)
        self.assertEqual((path.stat().st_mtime_ns, path.read_bytes()), before)

    def test_native_touch_failure_keeps_transport_replayable(self):
        queued = self.module.record_run_retrospective(self.home,
            task_id="fixture-task", run_id="fixture-run", project_id="fixture-project",
            session_id="fixture-session", task_instance_id="fixture-instance",
            occurred_at="2026-09-01T00:00:00Z", status="success", returncode=0,
            stop_reason="completed", report_passed=True, quiescent=True,
            findings_count=0, open_effects=0, evidence_sha256={"terminal": "a" * 64})
        self.assertEqual(queued["status"], "queued", queued)
        path, = (self.home / "experience/inbox").glob("*.json")
        original = path.read_bytes()
        touch = self.module._windows_store()["touch"]
        with mock.patch.dict(touch.__globals__, {"_set_time": mock.Mock(side_effect=PermissionError("fixture time failure"))}):
            result = self.module.maintenance(self.home, apply=True, now="2026-09-01T01:00:00Z")
        self.assertEqual(result["diagnostics"], ["maintenance_PermissionError"], result)
        self.assertEqual(result["merged"], 0, result)
        self.assertEqual(path.read_bytes(), original)
        result = self.module.maintenance(self.home, apply=True, now="2026-09-01T01:00:00Z")
        self.assertEqual(result["status"], "ready", result)
        self.assertEqual(result["merged"], 1, result)
        self.assertFalse(path.exists())

    def test_engineering_lock_excludes_native_peer_and_is_released(self):
        marker = self.home / "life/.engineering-maintenance.lock"
        source = (
            "import os,sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); "
            "import windows_secure_store as s; p=Path(sys.argv[2]); d=s.Directory(p.parent); "
            "f=d.open(p.name,os.O_RDWR)\n"
            "try:\n"
            " try: s.lock(f,blocking=False)\n"
            " except BlockingIOError: print('busy')\n"
            " else: print('available'); s.unlock(f)\n"
            "finally: os.close(f); d.close()\n"
        )
        def probe():
            result = subprocess.run([sys.executable, "-I", "-B", "-c", source,
                str(ROOT / "scripts/kb"), str(marker)], capture_output=True, text=True,
                encoding="utf-8", timeout=5, creationflags=subprocess.CREATE_NO_WINDOW, errors="replace")
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.strip()
        def observed(*args, **kwargs):
            self.assertEqual(probe(), "busy")
            return {"status": "fixture_ready"}
        with mock.patch.object(self.module, "_engineering_maintenance", side_effect=observed):
            result = self.module.engineering_maintenance(self.home, [self.home / "fixture-store"], persist_schedule=True)
        self.assertEqual(result["status"], "fixture_ready", result)
        self.assertEqual(probe(), "available")


if __name__ == "__main__":
    unittest.main()
