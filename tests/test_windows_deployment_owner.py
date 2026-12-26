"""Native read-only deployment-owner probes; only owned temporary processes."""
from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from tests.test_codex_plugin_install import load_installer


@unittest.skipUnless(os.name == "nt", "Windows native process handles")
class WindowsDeploymentOwnerTests(unittest.TestCase):
    def setUp(self):
        self.installer = load_installer()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / ".sulde"
        self.kb = self.home / "data/kb"
        self.kb.mkdir(parents=True)
        self.enterContext(mock.patch.dict(os.environ, {"SULDE_HOME": str(self.home)}))

    def child(self, code):
        child = subprocess.Popen([sys.executable, "-B", "-c", code],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW)
        def cleanup():
            if child.poll() is None:
                child.terminate()
            child.wait(timeout=10)
        self.addCleanup(cleanup)
        return child

    def lock_for(self, pid):
        path = self.installer.deployment_lock_dir(self.kb)
        path.mkdir(parents=True)
        raw = json.dumps({"schema_version": 1, "pid": pid, "token": "owned-test-owner",
                          "operation": "codex-plugin-install"}).encode()
        (path / "owner.json").write_bytes(raw)
        return path, raw

    def test_current_process_probe_is_readonly_and_never_uses_os_kill(self):
        with mock.patch.object(self.installer.os, "kill", side_effect=AssertionError("Windows liveness must never signal")):
            self.assertTrue(self.installer._process_is_alive(os.getpid()))

    def test_real_exited_owner_is_reclaimed_without_other_state_changes(self):
        child = self.child("pass")
        self.assertEqual(child.wait(timeout=10), 0)
        lock, _ = self.lock_for(child.pid)
        sentinel = self.kb / "preserve.bin"
        sentinel.write_bytes(b"unrelated fixture state")
        with self.installer._deployment_lock(self.kb):
            owner = json.loads((lock / "owner.json").read_bytes())
            self.assertEqual(owner["pid"], os.getpid())
            self.assertNotEqual(owner["token"], "owned-test-owner")
            self.assertEqual(sentinel.read_bytes(), b"unrelated fixture state")
        self.assertFalse(lock.exists())
        self.assertEqual(sentinel.read_bytes(), b"unrelated fixture state")

    def test_live_owned_child_is_not_signalled_or_reclaimed(self):
        child = self.child("import time; time.sleep(30)")
        lock, raw = self.lock_for(child.pid)
        with mock.patch.object(self.installer.os, "kill", side_effect=AssertionError("must not signal live owner")):
            with self.assertRaises(self.installer.InstallError):
                with self.installer._deployment_lock(self.kb):
                    self.fail("live owner was reclaimed")
        self.assertIsNone(child.poll())
        self.assertEqual((lock / "owner.json").read_bytes(), raw)

    def test_denied_or_unknown_process_probe_keeps_owner_evidence(self):
        lock, raw = self.lock_for(24680)
        for failure in (5, 6, 0):
            kernel = SimpleNamespace(OpenProcess=mock.Mock(return_value=None),
                WaitForSingleObject=mock.Mock(), CloseHandle=mock.Mock())
            with self.subTest(error=failure), mock.patch.object(ctypes, "WinDLL", return_value=kernel), \
                 mock.patch.object(ctypes, "get_last_error", return_value=failure), \
                 mock.patch.object(self.installer.os, "kill", side_effect=AssertionError("no signals")):
                with self.assertRaises(self.installer.InstallError):
                    with self.installer._deployment_lock(self.kb):
                        self.fail("unknown liveness was reclaimed")
                self.assertEqual((lock / "owner.json").read_bytes(), raw)
                kernel.WaitForSingleObject.assert_not_called()

    def test_wait_failure_is_not_a_dead_process_and_handle_is_closed(self):
        kernel = SimpleNamespace(OpenProcess=mock.Mock(return_value=123),
            WaitForSingleObject=mock.Mock(return_value=0xffffffff), CloseHandle=mock.Mock())
        with mock.patch.object(ctypes, "WinDLL", return_value=kernel), \
             mock.patch.object(self.installer.os, "kill", side_effect=AssertionError("no signals")):
            self.assertTrue(self.installer._process_is_alive(24680))
        kernel.OpenProcess.assert_called_once_with(0x00100000, False, 24680)
        kernel.WaitForSingleObject.assert_called_once_with(123, 0)
        kernel.CloseHandle.assert_called_once_with(123)


if __name__ == "__main__":
    unittest.main()
