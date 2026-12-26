"""Native locks in disposable directories; no Task Scheduler or model calls."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/kb"))
sys.path.insert(0, str(ROOT / "scripts/release"))
import windows_scheduler_admission as leases


class WindowsSchedulerAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def test_tasks_share_but_installer_is_exclusive_and_lock_persists(self):
        with leases.admission(self.root):
            with leases.admission(self.root):
                with self.assertRaisesRegex(RuntimeError, "lease is busy"):
                    with leases.admission(self.root, deployment=True):
                        self.fail("exclusive lease overlapped tasks")
        with leases.admission(self.root, deployment=True):
            with self.assertRaisesRegex(RuntimeError, "lease is busy"):
                with leases.admission(self.root):
                    self.fail("task overlapped deployment")
        self.assertTrue((self.root / ".windows-scheduler-admission/generation.lock").is_file())
        with leases.admission(self.root):
            pass

    def test_crashed_holder_does_not_silently_release_execution_claim(self):
        code = (
            "import os, sys\nfrom pathlib import Path\n"
            f"sys.path.insert(0, {str(ROOT / 'scripts/kb')!r})\n"
            "from windows_scheduler_admission import admission\n"
            f"with admission(Path({str(self.root)!r})):\n"
            "    os._exit(19)\n"
        )
        child = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True,
            timeout=20, creationflags=0x08000000 if os.name == "nt" else 0)
        self.assertEqual(child.returncode, 19, child.stderr)
        with self.assertRaisesRegex(RuntimeError, "unclosed task lease"):
            with leases.admission(self.root, deployment=True):
                self.fail("dead parent alone is not proof its children exited")

    def test_shared_task_lease_excludes_installer_across_processes(self):
        ready = self.root / "ready"
        code = (
            "import sys\nfrom pathlib import Path\n"
            f"sys.path.insert(0, {str(ROOT / 'scripts/kb')!r})\n"
            "from windows_scheduler_admission import admission\n"
            f"with admission(Path({str(self.root)!r})):\n"
            f"    Path({str(ready)!r}).touch()\n"
            "    sys.stdin.buffer.read(1)\n"
        )
        child = subprocess.Popen([sys.executable, "-B", "-c", code], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=0x08000000 if os.name == "nt" else 0)
        try:
            deadline = time.monotonic() + 10
            while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(ready.exists(), "child did not acquire shared lease")
            with leases.admission(self.root):
                pass
            with self.assertRaisesRegex(RuntimeError, "lease is busy"):
                with leases.admission(self.root, deployment=True):
                    self.fail("installer overlapped task in another process")
        finally:
            try:
                stdout, stderr = child.communicate(b"x", timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.communicate()
                raise
        self.assertEqual(child.returncode, 0, stderr)
        with leases.admission(self.root, deployment=True):
            pass

    def test_exception_retains_task_claim(self):
        with self.assertRaisesRegex(ValueError, "interrupted"):
            with leases.admission(self.root):
                raise ValueError("interrupted")
        with self.assertRaisesRegex(RuntimeError, "unclosed task lease"):
            with leases.admission(self.root, deployment=True):
                self.fail("unknown outcome admitted installation")

    def test_unknown_publication_evidence_blocks_deployment(self):
        with leases.admission(self.root):
            pass
        (self.root / ".windows-scheduler-admission/.publish-interrupted").write_bytes(b"partial")
        with self.assertRaisesRegex(RuntimeError, "unclosed task lease"):
            with leases.admission(self.root, deployment=True):
                self.fail("unknown evidence discarded")

    def test_installer_lock_rejects_running_task_and_cleans_only_its_marker(self):
        if os.name != "nt":
            self.skipTest("installer admission integration is Windows-only")
        import install_codex_plugin as installer
        with leases.admission(self.root):
            with self.assertRaisesRegex(RuntimeError, "lease is busy"):
                with installer._deployment_lock(self.root):
                    self.fail("installer reached effect scope")
            self.assertFalse((self.root / ".deployment.lock").exists())
        with installer._deployment_lock(self.root):
            self.assertTrue((self.root / ".deployment.lock/owner.json").is_file())
            with self.assertRaisesRegex(RuntimeError, "pending"):
                with leases.admission(self.root):
                    self.fail("task started during install")
        self.assertFalse((self.root / ".deployment.lock").exists())

    def test_pending_markers_are_read_only_refusals(self):
        for marker in leases.MARKERS:
            with self.subTest(marker=marker), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                path = root / marker
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"invalid")
                with self.assertRaisesRegex(RuntimeError, "not admitted"):
                    with leases.admission(root):
                        self.fail("corrupt pending marker admitted a task")
                self.assertEqual(path.read_bytes(), b"invalid")
                self.assertFalse((root / ".windows-scheduler-admission").exists())


if __name__ == "__main__":
    unittest.main()
