"""Real writers/readers; native Directory is an external service on POSIX.

The service fixture proves dispatch/publication protocol, never Windows ACLs.
Native tests below use the unmodified backend on an actual Windows machine.
"""
from contextlib import contextmanager
import errno
import hashlib
import json
import os
from pathlib import Path
import runpy
import stat
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

ROOT = Path(os.environ.get("PLATFORM_TEST_SOURCE", str(Path(__file__).resolve().parents[1]))).resolve()
sys.path.insert(0, str(ROOT / "scripts/kb"))
import task_context as context
import execution_assistance as assistance
from engineering_contract import EvaluationBudget, task_binding
from requirement_evidence import workspace_key


def budget():
    return EvaluationBudget(time.monotonic() + 5)


class DirectoryService:
    """Temporary POSIX file service replacing only the unavailable Win32 API."""
    fail = None
    flush_failures = 0
    flushes = 0
    after_flush = None
    leases = 0
    def __init__(self, path, *, private=True):
        self.path = Path(path)
        self.validate()
        type(self).leases += 1
        self.closed = False
    def validate(self):
        if not self.path.is_dir() or self.path.is_symlink():
            raise FileNotFoundError(self.path)
    def open(self, name, flags, *, private=True):
        self.validate()
        if Path(name).name != name: raise ValueError("leaf required")
        return os.open(self.path / name, flags | os.O_NOFOLLOW, 0o600)
    def validate_leaf(self, fd, name, **kwargs):
        opened, named = os.fstat(fd), (self.path / name).lstat()
        if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino):
            raise OSError("leaf changed")
    def publish(self, name, payload, *, replace=False):
        if type(self).fail is not None: type(self).fail(name)
        if not replace and (self.path / name).exists(): raise FileExistsError(name)
        temporary = self.path / (".fixture-" + str(time.time_ns()))
        with temporary.open("xb") as stream:
            stream.write(payload); stream.flush(); os.fsync(stream.fileno())
        temporary.replace(self.path / name)
        self.flush()
    def flush(self):
        type(self).flushes += 1
        if type(self).flush_failures:
            type(self).flush_failures -= 1
            raise OSError(errno.EIO, "injected post-rename flush failure")
        self.validate()
        if type(self).after_flush is not None:
            type(self).after_flush(self)
    def verify_bytes(self, name, expected):
        fd = self.open(name, os.O_RDONLY)
        try:
            if os.read(fd, len(expected) + 1) != expected:
                raise ValueError("receipt readback changed")
            self.validate_leaf(fd, name)
            info = os.fstat(fd)
            return (info.st_dev, info.st_ino), (info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        finally:
            os.close(fd)
    def close(self):
        if not self.closed:
            self.closed = True
            type(self).leases -= 1


def ensure_directory(path):
    Path(path).mkdir(parents=True, exist_ok=True, mode=0o700)
    return DirectoryService(path)


@contextmanager
def windows_service(module):
    service = types.ModuleType("windows_secure_store")
    service.Directory, service.ensure_private_directory = DirectoryService, ensure_directory
    class Entry:
        def __init__(self, entry): self.entry = entry
        def __getattr__(self, name): return getattr(self.entry, name)
        def stat(self, **kw):
            value = self.entry.stat(**kw)
            return types.SimpleNamespace(**{name: getattr(value, name) for name in dir(value) if name.startswith("st_")}, st_file_attributes=0)
    @contextmanager
    def scandir(path):
        with os.scandir(path) as entries: yield (Entry(e) for e in entries)
    proxy = types.SimpleNamespace(**{name: getattr(os, name) for name in dir(os) if name != "name"}, name="nt")
    proxy.scandir = scandir
    with mock.patch.dict(sys.modules, {"windows_secure_store": service}):
        reader = types.ModuleType("windows_source_io")
        reader.__dict__.update(runpy.run_path(str(ROOT / "scripts/kb/windows_source_io.py")))
        with mock.patch.dict(sys.modules, {"windows_source_io": reader}), mock.patch.object(module, "os", proxy), \
                mock.patch.object(module, "_directory", side_effect=AttributeError("Windows has no POSIX directory descriptor backend")):
            try: yield
            finally:
                DirectoryService.fail = None
                DirectoryService.flush_failures = 0
                DirectoryService.after_flush = None
                if DirectoryService.leases: raise AssertionError("native service lease leaked")


class WriteFixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root = self.base / "项目"; self.root.mkdir()
        self.home = self.base / "产品"
        patch = mock.patch.dict(os.environ, {"SULDE_HOME": str(self.home), "SULDE_KB_HOME": ""})
        patch.start(); self.addCleanup(patch.stop)
        self.source = self.root / "app.py"; self.source.write_text("def value():\n    return 1\n", encoding="utf-8")
        self.binding = task_binding(project_key="project", workspace_key=workspace_key(self.root), task_id="task",
            task_version="1", definition_sha256="a" * 64, caller_instance="session", adapter="test")
        self.params = {"binding": self.binding, "paths": ["app.py"], "symbols": ["value"]}
    def refresh(self): return context.refresh(self.root, self.params, budget())
    def choose(self, request="choice"):
        params = {"binding": self.binding}
        plan = assistance.plan(self.root, params, budget())
        return {**params, "request_id": request, "expected_revision": plan["revision"],
            "data": {"action": "choice", "plan_id": plan["plan_id"], "choice": "keep", "reason": "bounded"}}


@unittest.skipIf(os.name == "nt", "external-service controls; actual Windows covered below")
class WindowsWriteProtocolTests(WriteFixture):
    def test_context_normal_posix_control_and_windows_publish_readback(self):
        self.assertEqual(self.refresh()["cache_status"], "published")
        self.source.write_text("def value():\n    return 2\n", encoding="utf-8")
        with windows_service(context):
            self.assertEqual(context.query(self.root, self.params, budget())["status"], "located")
            result = self.refresh()
            self.assertEqual(result["cache_status"], "published", result)
            view = context.query(self.root, self.params, budget())
            self.assertIn("app.py", view["reused_paths"])
            self.assertEqual(view["sourceVersion"], result["sourceVersion"])

    def test_context_failed_pointer_keeps_old_pointer_and_query_fresh(self):
        original = self.refresh()
        base, location = context.cache_location(self.root, self.binding, context._revision(self.params))
        pointer = base / location / "current.json"; old = pointer.read_bytes()
        self.source.write_text("def value():\n    return 3\n", encoding="utf-8")
        with windows_service(context):
            def fail(name):
                if name == "current.json": raise OSError(errno.EIO, "injected publication failure")
            DirectoryService.fail = fail
            result = self.refresh()
            self.assertEqual(result["cache_status"], "unavailable")
            self.assertEqual(pointer.read_bytes(), old)
            view = context.query(self.root, self.params, budget())
            self.assertNotIn("app.py", view["reused_paths"])
            self.assertNotEqual(view["sourceVersion"], original["sourceVersion"])

    def test_assistance_normal_control_windows_idempotency_and_conflict(self):
        normal = self.choose()
        assistance.record(self.root, normal, budget())
        self.binding = {**self.binding, "task_id": "windows"}
        with windows_service(assistance):
            params = self.choose()
            first = assistance.record(self.root, params, budget())
            second = assistance.record(self.root, params, budget())
            self.assertEqual(first, second)
            history = assistance.rows(self.root, self.binding, budget())
            self.assertEqual(len(history), 1)
            self.assertEqual(history[0]["sha256"], first["sha256"])
            bad = {**params, "data": {**params["data"], "reason": "changed"}}
            with self.assertRaisesRegex(ValueError, "request identity conflict"):
                assistance.record(self.root, bad, budget())

    def test_assistance_publish_failure_keeps_history_and_allows_readback_recovery(self):
        with windows_service(assistance):
            params = self.choose()
            def fail(name): raise OSError(errno.EIO, "injected publication failure")
            DirectoryService.fail = fail
            with self.assertRaises(OSError): assistance.record(self.root, params, budget())
            self.assertEqual(assistance.rows(self.root, self.binding, budget()), [])
            DirectoryService.fail = None
            saved = assistance.record(self.root, params, budget())
            self.assertEqual(saved["revision"], 1)

    def test_visible_unsynced_receipt_requires_sync_in_both_duplicate_entries(self):
        with windows_service(assistance):
            params = self.choose()
            DirectoryService.flush_failures = 1
            with self.assertRaisesRegex(OSError, "post-rename flush"):
                assistance.record(self.root, params, budget())
            history = assistance.rows(self.root, self.binding, budget())
            self.assertEqual(len(history), 1)  # Rename happened, durability did not.
            saved = history[0]
            calls = {
                "record": lambda: assistance.record(self.root, params, budget()),
                "append": lambda: assistance._append(self.root, self.binding, params["request_id"],
                    params["expected_revision"], saved["payload"], saved["request_sha256"], budget()),
            }
            for entry, call in calls.items():
                with self.subTest(entry=entry):
                    DirectoryService.flush_failures = 1
                    with self.assertRaisesRegex(OSError, "post-rename flush"):
                        call()
                    DirectoryService.flush_failures = 0
                    before = DirectoryService.flushes
                    self.assertEqual(call(), saved)
                    self.assertGreater(DirectoryService.flushes, before)
                    self.assertEqual(len(assistance.rows(self.root, self.binding, budget())), 1)

    def test_duplicate_rejects_same_bytes_replaced_during_flush(self):
        with windows_service(assistance):
            params = self.choose()
            saved = assistance.record(self.root, params, budget())
            name = f"{saved['revision']:08d}-{assistance.digest(saved['request_id'])}.json"
            def replace(directory):
                DirectoryService.after_flush = None
                path = directory.path / name
                temporary = directory.path / ".external-replacement"
                temporary.write_bytes(path.read_bytes())
                temporary.replace(path)
            DirectoryService.after_flush = replace
            with self.assertRaisesRegex(ValueError, "changed during"):
                assistance.record(self.root, params, budget())
            self.assertEqual(assistance.record(self.root, params, budget()), saved)
            self.assertEqual(len(assistance.rows(self.root, self.binding, budget())), 1)

    def test_context_project_capacity_protects_other_slots(self):
        base, location = context.cache_location(self.root, self.binding, None)
        other = (base / location).parent / "another-overlay"; other.mkdir(parents=True)
        occupied = other / "occupied.detail.json"
        with occupied.open("wb") as stream: stream.truncate(64 * 1024 * 1024)
        with windows_service(context):
            self.assertEqual(self.refresh()["cache_status"], "unavailable")
        self.assertEqual(occupied.stat().st_size, 64 * 1024 * 1024)
        self.assertFalse((base / location / "current.json").exists())

    def test_context_changed_pointer_before_lock_is_not_overwritten(self):
        self.refresh()
        base, location = context.cache_location(self.root, self.binding, None)
        pointer = base / location / "current.json"
        foreign = json.dumps({"sha256": "b" * 64}).encode()
        original = DirectoryService.open
        def mutate(directory, name, flags, **kwargs):
            if name == ".guard.lock": pointer.write_bytes(foreign)
            return original(directory, name, flags, **kwargs)
        with windows_service(context), mock.patch.object(DirectoryService, "open", mutate):
            self.assertEqual(self.refresh()["cache_status"], "conflict")
        self.assertEqual(pointer.read_bytes(), foreign)


@unittest.skipUnless(os.name == "nt", "actual Windows filesystem/ACL/locking")
class WindowsWriteNativeTests(WriteFixture):
    def test_native_context_publication_and_assistance_idempotency(self):
        result = self.refresh()
        self.assertEqual(result["cache_status"], "published", result)
        self.assertIn("app.py", context.query(self.root, self.params, budget())["reused_paths"])
        params = self.choose()
        first = assistance.record(self.root, params, budget())
        self.assertEqual(assistance.record(self.root, params, budget()), first)
        self.assertEqual(len(assistance.rows(self.root, self.binding, budget())), 1)

    def test_native_cli_writes_and_fresh_mcp_process_consumes(self):
        entry = ROOT / "scripts/kb/engineering_entry.py"
        def cli(operation, params):
            done = subprocess.run([sys.executable, "-S", "-B", str(entry), "record", operation,
                "--root", str(self.root), "--input-json", json.dumps(params)], capture_output=True, timeout=10)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            return json.loads(done.stdout)["payload"]
        self.assertEqual(cli("context-refresh", self.params)["cache_status"], "published")
        params = {**self.choose(), "domain": "assistance-v1"}
        self.assertEqual(cli("feedback-outcome", params)["revision"], 1)
        calls = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "native-test", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "engineering_query",
                "arguments": {"operation": "assistance", "root": str(self.root), "parameters": {"binding": self.binding, "mode": "show"}}}}]
        env = {**os.environ, "SULDE_MCP_OBSERVE_INITIALIZE": "0", "SULDE_ENGINEERING_ROOTS": json.dumps([str(self.root)])}
        done = subprocess.run([sys.executable, "-S", "-B", str(ROOT / "tools/kb-mcp/server.py")],
            input="".join(json.dumps(row) + "\n" for row in calls).encode(), capture_output=True, env=env, timeout=10)
        self.assertEqual(done.returncode, 0, done.stderr)
        payload = json.loads(json.loads(done.stdout.splitlines()[1])["result"]["content"][0]["text"])["payload"]
        self.assertEqual(payload["revision"], 1)
        self.assertEqual(payload["latest"]["request_id"], params["request_id"])
