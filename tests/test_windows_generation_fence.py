"""Real Windows fence publication and terminal cleanup, in disposable KB roots."""
from __future__ import annotations

import copy
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from tests.test_codex_plugin_install import load_installer

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/kb"))
sys.path.insert(0, str(ROOT / "scripts/release"))
import generation_fence as fence
import install_transaction_journal as journal


@unittest.skipUnless(os.name == "nt", "native Windows directory durability")
class WindowsGenerationFenceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.kb = self.root / "kb"
        self.kb.mkdir()
        self.installer = load_installer()
        descriptor = dict(transaction_id="e" * 32, old_generation="old:" + "0" * 64,
            new_generation="new:" + "1" * 64, artifact={"path": str(self.root / "artifact")},
            runtime={"path": str(self.root / "runtime")}, registry={"codex_command": "fixture"},
            launcher={"path": str(self.root / "launcher")}, deployment={"path": str(self.kb / "deployment.json")},
            installed_tree={"path": str(self.root / "plugin")},
            expected_postconditions={"provider": "codex", "platform": "windows"})
        self.tx = journal.begin_transaction(self.kb / ".install-recovery", descriptor, snapshot_paths=())
        self.tx.append("prepared")

    def publish(self):
        with fence.fence_lock(self.kb):
            self.installer._write_generation_fence(self.kb,
                from_generation=self.tx.descriptor["old_generation"],
                to_generation=self.tx.descriptor["new_generation"],
                transaction_id=self.tx.transaction_id,
                transaction_descriptor_sha256=self.tx.descriptor_sha256)
        return self.installer._bound_transaction_fence(self.kb, self.tx)

    def terminal(self):
        self.tx.append("rollback_started")
        self.tx.append("rolled_back")

    def test_native_publish_readback_and_terminal_cleanup(self):
        expected = self.publish()
        self.assertEqual(expected["transaction_descriptor_sha256"], self.tx.descriptor_sha256)
        self.assertEqual(fence.read_fence(self.kb), expected)
        self.terminal()
        self.assertTrue(self.installer._finish_verified_transaction_cleanup(self.kb, self.tx, expected))
        self.assertFalse(fence.fence_path(self.kb).exists())
        self.assertFalse(self.tx.active_path.exists())
        self.assertFalse(fence.clear_fence(self.kb))

    def test_foreign_fence_cannot_clear_active_recovery(self):
        expected = self.publish()
        self.terminal()
        changed = copy.deepcopy(expected)
        changed["token"] = "f" * 32
        import json
        fence.fence_path(self.kb).write_text(json.dumps(changed), encoding="utf-8")
        with self.assertRaisesRegex(self.installer.InstallError, "retained transaction"):
            self.installer._finish_verified_transaction_cleanup(self.kb, self.tx, expected)
        self.assertTrue(self.tx.active_path.exists())
        self.assertEqual(fence.read_fence(self.kb), changed)

    def test_publication_flush_failure_is_not_reported_as_success(self):
        with mock.patch.object(fence, "_sync_directory", side_effect=OSError("injected flush failure")):
            with self.assertRaisesRegex(OSError, "flush failure"):
                self.publish()
        self.assertTrue(self.tx.active_path.exists())
        self.assertIsNotNone(self.installer._bound_transaction_fence(self.kb, self.tx))

    def test_clear_flush_failure_retains_parent_and_absent_retry_resyncs(self):
        expected = self.publish()
        self.terminal()
        with mock.patch.object(fence, "_sync_directory", side_effect=OSError("injected flush failure")):
            with self.assertRaisesRegex(self.installer.InstallError, "retained transaction"):
                self.installer._finish_verified_transaction_cleanup(self.kb, self.tx, expected)
        self.assertFalse(fence.fence_path(self.kb).exists())
        self.assertTrue(self.tx.active_path.exists())
        with mock.patch.object(fence, "_sync_directory", wraps=fence._sync_directory) as sync:
            self.assertFalse(self.installer._finish_verified_transaction_cleanup(self.kb, self.tx, None))
        sync.assert_called_once_with(self.kb)
        self.assertFalse(self.tx.active_path.exists())

    def test_absent_retry_does_not_release_parent_if_sync_still_fails(self):
        self.terminal()
        with mock.patch.object(fence, "_sync_directory", side_effect=OSError("injected flush failure")):
            with self.assertRaisesRegex(self.installer.InstallError, "retained transaction"):
                self.installer._finish_verified_transaction_cleanup(self.kb, self.tx, None)
        self.assertTrue(self.tx.active_path.exists())

    def test_absence_cleanup_does_not_ignore_unresolved_fence(self):
        expected = self.publish()
        self.terminal()
        with self.assertRaisesRegex(self.installer.InstallError, "retained transaction"):
            self.installer._finish_verified_transaction_cleanup(self.kb, self.tx, None)
        self.assertTrue(self.tx.active_path.exists())
        self.assertEqual(fence.read_fence(self.kb), expected)

    def test_second_process_waits_for_publication_then_reads_bound_generation(self):
        ready = self.root / "child-ready"
        code = (
            "import sys; from pathlib import Path; "
            f"sys.path.insert(0, {str(ROOT / 'scripts/kb')!r}); import generation_fence as f; "
            f"Path({str(ready)!r}).write_text('ready'); "
            f"\nwith f.fence_lock(Path({str(self.kb)!r})):\n"
            f" print(f.read_fence(Path({str(self.kb)!r}))['to_generation'], flush=True)\n"
        )
        with fence.fence_lock(self.kb):
            process = subprocess.Popen([sys.executable, "-B", "-c", code], stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, encoding="utf-8", creationflags=0x08000000, errors="replace")
            def cleanup():
                if process.poll() is None:
                    process.kill()
                process.communicate(timeout=5)
            self.addCleanup(cleanup)
            deadline = time.monotonic() + 10
            while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(ready.exists(), "fixture child did not start")
            self.assertIsNone(process.poll())
            fence.write_fence(self.kb, from_generation=None, to_generation=self.tx.descriptor["new_generation"])
        stdout, stderr = process.communicate(timeout=15)
        self.assertEqual(process.returncode, 0, stderr)
        self.assertEqual(stdout.strip(), self.tx.descriptor["new_generation"])

    def test_windows_gate_does_not_claim_posix_stable_entry_lineage(self):
        result = self.installer._stable_entry_migration_gate(self.root / "candidate", self.kb,
            "fixture", mock.Mock(side_effect=AssertionError("unexpected host call")), platform="windows")
        self.assertEqual(result, {"status": "legacy_unverified", "coverage": "not_assessed"})
        self.assertNotIn("lineage_origin", result)


if __name__ == "__main__":
    unittest.main()
