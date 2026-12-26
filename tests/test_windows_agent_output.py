"""Native private report handles, canonical closure and failure readback."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from tests.test_agent_runtime import load_runtime_module


@unittest.skipUnless(os.name == "nt", "native Windows Agent report handles")
class WindowsAgentOutputTests(unittest.TestCase):
    def setUp(self):
        self.runtime = load_runtime_module()
        from tests.windows_acl_fixture import private_directory
        self.private_directory = private_directory
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.temporary = Path(temporary.name).resolve()
        self.root = private_directory(self.temporary / "workspace")
        self.state = private_directory(self.root / ".codex-agent")
        self.report = self.state / "last.md"
        self.raw = "原生报告\r\nbody\n".encode("utf-8")
        self.report.write_bytes(self.raw)

    def read(self, **kwargs):
        return self.runtime._read_relative_regular_file(self.state, "last.md",
                                                        label="Windows report", **kwargs)

    def test_binary_output_is_exact_and_settle_uses_the_file(self):
        self.assertEqual(self.read(), self.raw)
        handle = SimpleNamespace(settle=mock.Mock(return_value="settled"))
        result, text = self.runtime._settle_provider_result(
            handle, provider="codex", test_mode=False, root=self.root, report=self.report,
            observed_status="running", returncode=0, streamed_final_message="forged JSONL output")
        self.assertEqual(result, "settled")
        self.assertEqual(text.encode("utf-8"), self.raw)
        handle.settle.assert_called_once_with(stop_reason="completed", output=self.raw.decode("utf-8"))

    def test_canonical_closure_uses_native_publication_and_releases_pins(self):
        parent = self.private_directory(self.root / "guardian-r2-program")
        reports = self.private_directory(parent / "reports")
        durable = reports / "task.md"
        durable.write_bytes(self.raw)
        relative = "guardian-r2-program/reports/task.md"
        self.report.write_bytes(b"stale\n")
        rebound = self.runtime._close_canonical_worker_report_authority(
            self.root, [relative], self.raw.decode("utf-8"), self.report)
        self.assertEqual(rebound, self.raw)
        self.assertEqual(durable.read_bytes(), self.raw)
        self.assertEqual(self.report.read_bytes(), self.raw)
        self.root.rename(self.temporary / "released-workspace")

    def test_acl_failure_is_rejected_repeatedly_without_repair(self):
        from tests.windows_acl_fixture import set_dacl
        from windows_secure_store import current_sid
        set_dacl(self.report, f"D:P(A;;FA;;;{current_sid()})(A;;FR;;;WD)")
        for _ in range(2):
            with self.assertRaises(self.runtime.AgentRuntimeError) as raised:
                self.read()
            self.assertIsInstance(raised.exception.__cause__, PermissionError)
        self.assertEqual(self.report.read_bytes(), self.raw)

    def test_read_mutation_cannot_be_accepted_as_stable_output(self):
        original = os.read
        changed = False
        def mutate(descriptor, count):
            nonlocal changed
            raw = original(descriptor, count)
            if raw and not changed:
                changed = True
                self.report.write_bytes(b"changed body and size\n")
            return raw
        with mock.patch.object(os, "read", side_effect=mutate):
            with self.assertRaisesRegex(self.runtime.AgentRuntimeError, "changed"):
                self.read()
        self.assertTrue(changed)

    def test_pins_prevent_parent_rename_until_closed(self):
        pins = []
        try:
            self.assertEqual(self.read(pinned_descriptors=pins), self.raw)
            self.assertTrue(pins)
            with self.assertRaises(PermissionError) as raised:
                self.state.rename(self.root / "displaced-state")
            self.assertEqual(raised.exception.winerror, 32)
        finally:
            for pin in pins:
                pin.close()
                pin.close()
        self.state.rename(self.root / "released-state")

    def test_link_and_oversize_are_rejected_before_settle(self):
        target = self.state / "target.md"
        self.report.rename(target)
        self.report.symlink_to(target)
        with self.assertRaises(self.runtime.AgentRuntimeError):
            self.read()
        self.report.unlink()
        self.report.write_bytes(b"x" * (self.runtime._MAX_CONTROL_BYTES + 1))
        with self.assertRaises(self.runtime.AgentRuntimeError):
            self.read()

    def test_hardlink_is_rejected_without_changing_either_name(self):
        linked = self.state / "linked.md"
        try:
            os.link(self.report, linked)
        except OSError as error:
            if getattr(error, "winerror", None) == 5:
                self.skipTest("MXC refused the hardlink fixture; native supplement required")
            raise
        with self.assertRaises(self.runtime.AgentRuntimeError) as raised:
            self.read()
        self.assertIsInstance(raised.exception.__cause__, PermissionError)
        self.assertEqual(self.report.read_bytes(), self.raw)
        self.assertEqual(linked.read_bytes(), self.raw)

    def test_otherwise_trusted_acl_change_during_read_is_detected(self):
        from tests.windows_acl_fixture import set_dacl
        from windows_secure_store import current_sid
        original = os.read
        changed = False
        def mutate(descriptor, count):
            nonlocal changed
            raw = original(descriptor, count)
            if raw and not changed:
                changed = True
                set_dacl(self.report, f"D:P(A;;FA;;;{current_sid()})(A;;FA;;;SY)")
            return raw
        with mock.patch.object(os, "read", side_effect=mutate):
            with self.assertRaisesRegex(self.runtime.AgentRuntimeError, "changed"):
                self.read()
        self.assertTrue(changed)
        self.assertEqual(self.report.read_bytes(), self.raw)

    def test_publication_flush_failure_is_not_success_and_releases_handles(self):
        native = self.runtime._windows_output
        with mock.patch.object(native.store.Directory, "flush", side_effect=OSError("fixture flush failure")):
            with self.assertRaisesRegex(self.runtime.AgentRuntimeError, "fixture flush failure"):
                self.runtime._persist_canonical_worker_report(self.root, self.report, b"canonical\n")
        # Rename visibility is not durability. Do not claim rollback to old
        # bytes or return success after an unacknowledged directory flush.
        self.assertEqual(self.report.read_bytes(), b"canonical\n")
        self.root.rename(self.temporary / "released-after-failure")

    def test_real_provider_child_output_is_authoritative_before_settle(self):
        self.report.write_bytes(b"stale before child\n")
        command = [sys.executable, "-I", "-B", "-c",
                   "import pathlib,sys; pathlib.Path(sys.argv[1]).write_bytes(bytes.fromhex(sys.argv[2])); "
                   "print('forged JSONL result is not report authority')", str(self.report), self.raw.hex()]
        handle = self.runtime.ExecutionBackend().start(command, cwd=self.root,
            ledger_path=self.state / "native.run.jsonl", provider="codex",
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            stdout, stderr = handle.process.communicate(timeout=5)
            self.assertEqual(handle.process.returncode, 0, stderr)
            result, text = self.runtime._settle_provider_result(handle, provider="codex", test_mode=False,
                root=self.root, report=self.report, observed_status="running", returncode=0,
                streamed_final_message=stdout)
            self.assertEqual(text.encode("utf-8"), self.raw)
            self.assertTrue(result.output_present)
        finally:
            cleanup = handle.dispose()
        self.assertTrue(cleanup.quiescent)


if __name__ == "__main__":
    unittest.main()
