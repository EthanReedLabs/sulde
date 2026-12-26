"""Owned-start gate, external native failures, and real Windows lifecycle."""
from contextlib import contextmanager
from contextlib import ExitStack
import ctypes
import errno
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/kb"))
import process_lifecycle as lifecycle
from tests.test_platform_process_entry import NativeTreeService


class ProcessTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "external Win32 service controls")
    def test_interrupt_keeps_first_job_cleanup_result_through_dispose(self):
        import execution_backend as backend
        for failed in (False, True):
            with self.subTest(query_failed=failed), tempfile.TemporaryDirectory() as temporary:
                handle = backend.ExecutionBackend(cleanup_grace=.1).start(
                    [sys.executable, "-B", "-c", "print('done')"], cwd=Path(temporary),
                    ledger_path=Path(temporary) / "run.jsonl", provider="codex",
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                handle.process.communicate(timeout=5)
                handle._windows_job = 123
                service = NativeTreeService(False); service.leader = False
                if failed:
                    def fail(*args): raise OSError(errno.EACCES, "job query failed")
                    service.QueryInformationJobObject.call = fail
                proxy = types.SimpleNamespace(**{name: getattr(os, name) for name in dir(os) if name != "name"}, name="nt")
                with mock.patch.object(backend, "os", proxy), mock.patch.object(ctypes, "WinDLL", return_value=service, create=True), \
                        mock.patch.object(backend.subprocess, "run") as fallback:
                    handle.interrupt("timeout")
                    handle.settle(stop_reason="timeout")
                    cleanup = handle.dispose(); again = handle.dispose()
                self.assertEqual(cleanup.quiescent, not failed)
                self.assertEqual(bool(cleanup.errors), failed)
                self.assertEqual(cleanup.tree_scope, "windows-job")
                self.assertEqual(again.quiescent, cleanup.quiescent)
                self.assertEqual(service.closed, 1)
                fallback.assert_not_called()

    def gate_roundtrip(self, argv, flags):
        import execution_backend
        raw = bytearray()
        wrapper = mock.Mock()
        startup = type("Startup", (), {"__init__": lambda self, **kw: self.__dict__.update(kw)})
        crt = types.SimpleNamespace(get_osfhandle=lambda fd: fd, open_osfhandle=lambda fd, mode: fd)
        with ExitStack() as stack:
            stack.enter_context(mock.patch.dict(sys.modules, {"msvcrt": crt}))
            stack.enter_context(mock.patch.object(subprocess, "STARTUPINFO", startup, create=True))
            stack.enter_context(mock.patch.object(os, "set_handle_inheritable", create=True))
            stack.enter_context(mock.patch.object(lifecycle.subprocess, "Popen", return_value=wrapper))
            stack.enter_context(mock.patch.object(execution_backend, "_windows_job_for", return_value=123))
            def write(fd, value): raw.extend(value); return len(value)
            stack.enter_context(mock.patch.object(os, "write", side_effect=write))
            launched = lifecycle._spawn_windows(argv, creationflags=flags)
        self.assertEqual(lifecycle.take_windows_job(launched), 123)
        decoded = json.loads(raw)
        delivered_flags = decoded.get("creationflags", 0) if isinstance(decoded, dict) else 0
        self.assertEqual(delivered_flags, flags)
        reader, writer = os.pipe()
        try:
            os.write(writer, raw); os.close(writer); writer = -1
            target = mock.MagicMock(); target.__enter__.return_value = target; target.wait.return_value = 0
            with mock.patch.dict(sys.modules, {"msvcrt": crt}), \
                    mock.patch.object(os, "O_BINARY", 0, create=True), \
                    mock.patch.object(os, "O_NOINHERIT", 0, create=True), \
                    mock.patch.object(lifecycle.subprocess, "Popen", return_value=target) as create:
                self.assertEqual(lifecycle._child(reader), 0)
                reader = -1
            self.assertEqual(create.call_args.args[0], argv)
            self.assertEqual(create.call_args.kwargs.get("creationflags", 0), flags)
        finally:
            if reader >= 0: os.close(reader)
            if writer >= 0: os.close(writer)

    @unittest.skipIf(os.name == "nt", "external Win32 service controls")
    def test_valid_empty_argument_survives_the_actual_gate(self):
        self.gate_roundtrip(["python", "-c", ""], 0)

    @unittest.skipIf(os.name == "nt", "external Win32 service controls")
    def test_target_console_flags_survive_the_actual_gate(self):
        self.gate_roundtrip(["python", "-c", "pass"], 0x08000200)

    @unittest.skipIf(os.name == "nt", "external Win32 service controls")
    def test_escape_or_suspended_flags_never_start_a_wrapper(self):
        with mock.patch.dict(sys.modules, {"msvcrt": types.SimpleNamespace()}), \
                mock.patch.object(lifecycle.subprocess, "Popen") as create:
            for flags in (0x01000000, 4, True, -1):
                with self.subTest(flags=flags), self.assertRaisesRegex(ValueError, "creation flags"):
                    lifecycle._spawn_windows(["never-started"], creationflags=flags)
        create.assert_not_called()

    def test_invalid_startup_deadlines_are_rejected_before_any_process(self):
        with mock.patch.object(lifecycle.subprocess, "Popen") as spawn:
            for timeout in (None, False, 0, -1, float("inf"), float("nan")):
                with self.subTest(timeout=timeout), self.assertRaisesRegex(ValueError, "bounded startup"):
                    lifecycle._spawn_windows(["not-started"], startup_timeout=timeout)
        spawn.assert_not_called()

    def test_actual_process_input_output_and_owned_cleanup(self):
        process = lifecycle.spawn_owned([sys.executable, "-X", "utf8", "-B", "-c", "import sys; print(sys.stdin.read())"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
            start_new_session=os.name != "nt")
        try:
            output, error = process.communicate("中文 input", timeout=5)
            self.assertEqual(process.returncode, 0, error)
            self.assertEqual(output.strip(), "中文 input")
        finally: lifecycle.dispose_owned(process)

    @unittest.skipIf(os.name == "nt", "injected Win32 boundary on POSIX")
    def test_job_failure_never_delivers_target_command_and_reaps_wrapper(self):
        import execution_backend
        process = mock.Mock()
        fake_crt = types.SimpleNamespace(get_osfhandle=lambda value: value)
        startup = type("Startup", (), {"__init__": lambda self, **kw: self.__dict__.update(kw)})
        with mock.patch.dict(sys.modules, {"msvcrt": fake_crt}), \
                mock.patch.object(subprocess, "STARTUPINFO", startup, create=True), \
                mock.patch.object(os, "set_handle_inheritable", create=True), \
                mock.patch.object(lifecycle.subprocess, "Popen", return_value=process) as spawn, \
                mock.patch.object(execution_backend, "_windows_job_for", return_value=None), \
                mock.patch.object(os, "write", wraps=os.write) as deliver:
            with self.assertRaisesRegex(OSError, "before target start"):
                lifecycle._spawn_windows(["never-started-business"])
        deliver.assert_not_called()
        process.kill.assert_called_once(); process.wait.assert_called_once()
        self.assertNotIn("never-started-business", spawn.call_args.args[0])

    @unittest.skipIf(os.name == "nt", "injected stalled native reader")
    def test_stalled_startup_delivery_is_bounded_and_reaps_sender(self):
        import execution_backend
        readers = []
        process = mock.Mock()
        def spawn(argv, **kwargs):
            readers.append(os.dup(int(argv[-1])))
            return process
        def close_job(job):
            os.close(readers.pop())
            return True
        startup = type("Startup", (), {"__init__": lambda self, **kw: self.__dict__.update(kw)})
        with mock.patch.dict(sys.modules, {"msvcrt": types.SimpleNamespace(get_osfhandle=lambda value: value)}), \
                mock.patch.object(subprocess, "STARTUPINFO", startup, create=True), \
                mock.patch.object(os, "set_handle_inheritable", create=True), \
                mock.patch.object(lifecycle.subprocess, "Popen", side_effect=spawn), \
                mock.patch.object(execution_backend, "_windows_job_for", return_value=123), \
                mock.patch.object(execution_backend, "_close_windows_handle", side_effect=close_job):
            started = time.monotonic()
            with self.assertRaisesRegex(OSError, "delivery timed out"):
                lifecycle._spawn_windows(["not-executed", "中" * 20000], startup_timeout=.03)
            self.assertLess(time.monotonic() - started, 1)
        self.assertEqual(readers, [])
        process.kill.assert_called_once(); process.wait.assert_called_once()

    @unittest.skipIf(os.name == "nt", "injected native job query")
    def test_job_shutdown_proves_zero_active_and_closes_once(self):
        service = NativeTreeService(True)
        with mock.patch.object(ctypes, "WinDLL", return_value=service, create=True):
            lifecycle.finish_windows_job(123)
        self.assertFalse(service.leader); self.assertFalse(service.descendant)
        self.assertEqual(service.closed, 1)

    @unittest.skipIf(os.name == "nt", "injected native query failure")
    def test_failed_query_is_not_quiescent_and_still_closes(self):
        service = NativeTreeService(True)
        def fail(*args): raise OSError(errno.EACCES, "injected query error")
        service.QueryInformationJobObject.call = fail
        with mock.patch.object(ctypes, "WinDLL", return_value=service, create=True):
            with self.assertRaises(OSError): lifecycle.finish_windows_job(123)
        self.assertEqual(service.closed, 1)


@unittest.skipUnless(os.name == "nt", "actual Windows Job membership / handles")
class WindowsTreeNativeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
    def command(self, *, exit_root=False):
        child = "import os,time,pathlib; pathlib.Path(%r).write_text(str(os.getpid())); time.sleep(30)" % str(self.root / "child.pid")
        parent = ("import subprocess,sys,time,pathlib; "
            "subprocess.Popen([sys.executable,'-B','-c',%r],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); "
            "p=pathlib.Path(%r); " % (child, str(self.root / "child.pid")))
        parent += "\nwhile not p.exists(): time.sleep(.01)\n"
        parent += "raise SystemExit(0)\n" if exit_root else "time.sleep(30)\n"
        return [sys.executable, "-B", "-c", parent]
    def ready(self):
        deadline = time.monotonic() + 5
        marker = self.root / "child.pid"
        while (not marker.exists() or not marker.read_text()) and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(marker.exists() and bool(marker.read_text()))
        pid = int(marker.read_text())
        from ctypes import wintypes as W
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes, kernel.OpenProcess.restype = [W.DWORD, W.BOOL, W.DWORD], W.HANDLE
        kernel.WaitForSingleObject.argtypes, kernel.WaitForSingleObject.restype = [W.HANDLE, W.DWORD], W.DWORD
        kernel.CloseHandle.argtypes, kernel.CloseHandle.restype = [W.HANDLE], W.BOOL
        handle = kernel.OpenProcess(0x100000, False, pid)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        self.child_handle, self.child_kernel = handle, kernel
        def close_child():
            if not kernel.CloseHandle(handle):
                raise ctypes.WinError(ctypes.get_last_error())
        self.addCleanup(close_child)
        self.assertEqual(kernel.WaitForSingleObject(handle, 0), 258, "positive control: child must be alive")
    def assert_child_gone(self):
        # Retain the exact pre-cleanup process object; no PID reuse, access
        # failure or only-leader observation can turn into a false success.
        self.assertEqual(self.child_kernel.WaitForSingleObject(self.child_handle, 5000), 0)
    def test_root_exit_then_dispose_removes_descendant_and_keeps_neighbor(self):
        neighbor = subprocess.Popen([getattr(sys, "_base_executable", sys.executable), "-B", "-c", "import time; time.sleep(30)"])
        process = lifecycle.spawn_owned(self.command(exit_root=True))
        try:
            self.assertEqual(process.wait(timeout=5), 0); self.ready()
            self.assertTrue(neighbor.poll() is None)
            lifecycle.dispose_owned(process); lifecycle.dispose_owned(process)
            self.assert_child_gone()
            self.assertTrue(neighbor.poll() is None)
        finally:
            lifecycle.dispose_owned(process)
            neighbor.terminate(); neighbor.wait(timeout=5)
    def test_explicit_stop_removes_tree(self):
        process = lifecycle.spawn_owned(self.command())
        try:
            self.ready(); lifecycle.stop_owned(process); self.assert_child_gone()
        finally: lifecycle.dispose_owned(process)
    def test_parent_hard_exit_closes_job_and_removes_tree(self):
        code = ("import os,sys,time,pathlib; sys.path.insert(0,%r); from process_lifecycle import spawn_owned; "
            "process=spawn_owned(%r); p=pathlib.Path(%r)\n" % (str(ROOT / "scripts/kb"), self.command(), str(self.root / "child.pid")))
        release = self.root / "release-parent"
        code += "\nwhile not p.exists(): time.sleep(.01)\n"
        code += "while not pathlib.Path(%r).exists(): time.sleep(.01)\nos._exit(0)\n" % str(release)
        parent = subprocess.Popen([sys.executable, "-B", "-c", code])
        try:
            self.ready(); release.write_bytes(b"exit")
            self.assertEqual(parent.wait(timeout=10), 0); self.assert_child_gone()
        finally:
            if parent.poll() is None: parent.kill(); parent.wait(timeout=5)
