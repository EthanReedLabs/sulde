"""Same old/new Windows stop callback with an external native-job service."""
import ctypes
import importlib.util
import os
from pathlib import Path
import sys
import types
import unittest
from unittest import mock

ROOT = Path(os.environ.get("PLATFORM_TEST_SOURCE", str(Path(__file__).resolve().parents[1]))).resolve()
sys.path.insert(0, str(ROOT / "scripts/kb"))
spec = importlib.util.spec_from_file_location("platform_capture", ROOT / "scripts/release/release_capture.py")
capture = importlib.util.module_from_spec(spec); spec.loader.exec_module(capture)


class NativeCall:
    def __init__(self, call): self.call = call
    def __call__(self, *args): return self.call(*args)


class NativeTreeService:
    def __init__(self, descendant):
        self.leader, self.descendant, self.closed = True, descendant, 0
        self.QueryInformationJobObject = NativeCall(self.query)
        self.TerminateJobObject = NativeCall(self.terminate)
        self.CloseHandle = NativeCall(self.close)
    def query(self, handle, kind, value, size, _):
        value._obj.active = int(self.leader) + int(self.descendant)
        return True
    def terminate(self, handle, code):
        self.leader = self.descendant = False
        return True
    def close(self, handle): self.closed += 1; return True


class Process:
    def __init__(self, service):
        self.service = service
        self._sulde_job_owned = True
        self._sulde_windows_job = 123
        self.pid = 456  # Fixture identity, never passed to any native kill API.
    def kill(self): self.service.leader = False
    def wait(self, timeout=None): return 1


@unittest.skipIf(os.name == "nt", "external-service shape controls")
class StopProtocolTests(unittest.TestCase):
    def test_normal_root_and_descendant_stop_share_the_actual_callback(self):
        for descendant in (False, True):
            with self.subTest(descendant=descendant):
                service = NativeTreeService(descendant)
                process = Process(service)
                proxy = types.SimpleNamespace(**{name: getattr(os, name) for name in dir(os) if name != "name"}, name="nt")
                with mock.patch.object(capture, "os", proxy), mock.patch.object(ctypes, "WinDLL", return_value=service, create=True):
                    code = capture._stop(process)
                self.assertEqual(code, 1)
                self.assertFalse(service.leader)
                self.assertFalse(service.descendant, "stop left the owned descendant alive")
