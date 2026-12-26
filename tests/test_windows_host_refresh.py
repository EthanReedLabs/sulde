"""Existing-host reload, with native Windows transport opt-in and no paid model."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/kb"))
sys.path.insert(0, str(ROOT / "scripts/release"))
import windows_host_refresh as refresh
from codex_hook_trust import EVENTS, NativeRejected, TrustError
from codex_host_client import HostClient


def owned_windows_process(argv, **kwargs):
    """Assign a disposable process before it can spawn any fixture children."""
    import ctypes as C
    from ctypes import wintypes as W
    from execution_backend import _windows_job_for, _close_windows_handle
    process = subprocess.Popen(argv, **kwargs,
        creationflags=subprocess.CREATE_NO_WINDOW | 0x4)  # CREATE_SUSPENDED
    job = _windows_job_for(process)
    try:
        if job is None:
            raise RuntimeError("fixture host requires owned process-tree cleanup")
        resume = C.WinDLL("ntdll").NtResumeProcess
        resume.argtypes, resume.restype = [W.HANDLE], W.LONG
        if resume(W.HANDLE(int(process._handle))) < 0:
            raise RuntimeError("owned fixture process could not resume")
    except BaseException:
        if job is not None:
            _close_windows_handle(job)
        if process.poll() is None:
            process.kill()
        process.wait(timeout=3)
        raise
    return process, job


def finish_windows_job(job):
    """Wait for the owned job, not a global process scan or a guessed PID."""
    import ctypes as C
    from ctypes import wintypes as W
    from execution_backend import _close_windows_handle

    class Accounting(C.Structure):
        _fields_ = [("times", C.c_longlong * 4), ("faults", W.DWORD),
                    ("total", W.DWORD), ("active", W.DWORD), ("terminated", W.DWORD)]

    kernel = C.WinDLL("kernel32", use_last_error=True)
    terminate = kernel.TerminateJobObject
    terminate.argtypes, terminate.restype = [W.HANDLE, W.UINT], W.BOOL
    query = kernel.QueryInformationJobObject
    query.argtypes = [W.HANDLE, C.c_int, C.c_void_p, W.DWORD, C.c_void_p]
    query.restype = W.BOOL
    try:
        if not terminate(W.HANDLE(job), 0):
            raise C.WinError(C.get_last_error())
        deadline = time.monotonic() + 3
        while True:
            value = Accounting()
            if not query(W.HANDLE(job), 1, C.byref(value), C.sizeof(value), None):
                raise C.WinError(C.get_last_error())
            if value.active == 0:
                return
            if time.monotonic() >= deadline:
                raise AssertionError("owned fixture job did not become empty")
            time.sleep(.02)
    finally:
        if not _close_windows_handle(job):
            raise AssertionError("owned fixture job handle did not close")


class RPC:
    def __init__(self, root, config):
        self.root, self.config, self.calls = root, config, []
        self.ids = ["current"]
        self.fault = None
        self.payload = {"data": [{"cwd": str(root), "errors": [], "hooks": [
            {"key": "fixture:" + event, "eventName": event, "source": "plugin",
             "sourcePath": str(root / "plugin/hooks/hooks.json"), "pluginId": "sulde@sulde-local",
             "handlerType": "command", "enabled": True, "isManaged": False,
             "trustStatus": "trusted", "currentHash": "sha256:" + "a" * 64}
            for event in EVENTS]}]}

    def call(self, method, params):
        self.calls.append((method, params))
        if method == "thread/loaded/list":
            return {"data": self.ids, "nextCursor": None}
        if method == "config/read":
            return {"layers": [{"name": {"type": "user", "file": str(self.config)}, "version": "v1"}]}
        if method == "config/batchWrite":
            if self.fault == "CAS":
                raise NativeRejected("CAS conflict", -32000)
            if self.fault == "timeout":
                raise TimeoutError("unobserved reload")
            if self.fault == "writer":
                self.config.write_bytes(b"# concurrent user edit\n")
            if self.fault == "thread":
                self.ids = []
            return {"status": "ok", "filePath": str(self.config), "version": "v2"}
        if method == "hooks/list":
            return copy.deepcopy(self.payload)
        if method == "skills/list":
            if self.fault == "catalog":
                raise NativeRejected("catalog unavailable", -32601)
            return {"data": [{"cwd": str(self.root), "errors": [], "skills": []}]}
        raise AssertionError("unexpected native operation: " + method)


class ReloadTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.config = self.root / "config.toml"
        self.original = b'# preserve notify, other plugins and all permissions\nnotify = []\n'
        self.config.write_bytes(self.original)
        self.client = RPC(self.root, self.config)
        self.verify = mock.Mock()

    def reload(self):
        return refresh.reload(self.client, config_file=self.config, cwd=self.root,
            plugin_root=self.root / "plugin", plugin_id="sulde@sulde-local",
            verify_identity=self.verify, thread_id="current")

    def test_existing_host_reload_is_not_live_acceptance_or_configuration_edit(self):
        result = self.reload()
        self.assertEqual(result["status"], "native_reload_acknowledged")
        self.assertEqual(result["live_execution"], "unobserved")
        self.assertTrue(result["current_thread_preserved"])
        self.assertFalse(result["host_restarted"])
        self.assertEqual(result["skill_catalog"], {"status": "discovery_reloaded", "live_adoption": "unobserved"})
        self.assertEqual(self.config.read_bytes(), self.original)
        self.assertEqual([params for method, params in self.client.calls if method == "config/batchWrite"],
            [{"filePath": str(self.config), "expectedVersion": "v1", "edits": [], "reloadUserConfig": True}])
        self.assertEqual({method for method, _ in self.client.calls},
            {"thread/loaded/list", "config/read", "config/batchWrite", "hooks/list", "skills/list"})
        self.assertEqual(self.verify.call_count, 3)

    def test_catalog_failure_keeps_runtime_ack_and_does_not_repeat_reload(self):
        self.client.fault = "catalog"
        result = self.reload()
        self.assertEqual(result["status"], "native_reload_acknowledged")
        self.assertEqual(result["skill_catalog"]["status"], "unconfirmed")
        self.assertEqual(sum(method == "config/batchWrite" for method, _ in self.client.calls), 1)

    def test_missing_thread_and_identity_change_never_write(self):
        self.client.ids = []
        with self.assertRaisesRegex(TrustError, "not loaded"):
            self.reload()
        self.client.ids = ["current"]
        self.verify.side_effect = TrustError("identity changed")
        with self.assertRaisesRegex(TrustError, "identity changed"):
            self.reload()
        self.assertNotIn("config/batchWrite", [method for method, _ in self.client.calls])

    def test_cas_and_timeout_are_not_retried(self):
        for fault, error in (("CAS", NativeRejected), ("timeout", TimeoutError)):
            with self.subTest(fault=fault):
                self.client.calls.clear()
                self.client.fault = fault
                with self.assertRaises(error):
                    self.reload()
                self.assertEqual(sum(method == "config/batchWrite" for method, _ in self.client.calls), 1)
                self.assertEqual(self.config.read_bytes(), self.original)

    def test_concurrent_writer_is_retained_not_overwritten(self):
        self.client.fault = "writer"
        with self.assertRaisesRegex(TrustError, "concurrent writer retained"):
            self.reload()
        self.assertEqual(self.config.read_bytes(), b"# concurrent user edit\n")
        self.assertEqual(sum(method == "config/batchWrite" for method, _ in self.client.calls), 1)

    def test_disabled_untrusted_duplicate_and_wrong_source_are_not_hot_success(self):
        original = copy.deepcopy(self.client.payload)
        for field, value in (("trustStatus", "untrusted"), ("enabled", False),
                             ("sourcePath", str(self.root / "foreign/hooks.json"))):
            with self.subTest(field=field), self.assertRaises(TrustError):
                self.client.payload = copy.deepcopy(original)
                self.client.payload["data"][0]["hooks"][0][field] = value
                self.reload()
        self.client.payload = copy.deepcopy(original)
        self.client.payload["data"][0]["hooks"].append(original["data"][0]["hooks"][0])
        with self.assertRaises(TrustError):
            self.reload()

    def test_disappeared_thread_does_not_claim_preserved_conversation(self):
        self.client.fault = "thread"
        with self.assertRaisesRegex(TrustError, "disappeared"):
            self.reload()


@unittest.skipUnless(os.name == "nt", "Windows Winsock ABI")
class WindowsSocketTests(unittest.TestCase):
    def test_kernel_zero_byte_count_requires_a_populated_pid(self):
        import ctypes as C
        from ctypes import wintypes as W
        import windows_host_socket as native
        connection = mock.Mock()
        connection.fileno.return_value = 42
        for pid, count, accepted in ((23480, 0, True), (23480, 4, True), (0, 0, False), (23480, 8, False)):
            def ioctl(handle, code, incoming, size, output, output_size, returned, overlapped, completion):
                C.cast(output, C.POINTER(W.ULONG)).contents.value = pid
                C.cast(returned, C.POINTER(W.DWORD)).contents.value = count
                return 0
            with self.subTest(pid=pid, count=count), mock.patch.object(native, "_ioctl", side_effect=ioctl):
                if accepted:
                    self.assertEqual(native.UnixSocket.peer_pid(connection), pid)
                else:
                    with self.assertRaises(TrustError):
                        native.UnixSocket.peer_pid(connection)

    def test_directory_and_socket_are_released_at_their_actual_boundaries(self):
        import windows_host_socket as native
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary).resolve() / "rpc.sock"
            for peer in (42, 43):
                directory = SimpleNamespace(close=mock.Mock())  # no context-manager API
                connection = mock.Mock()
                connection.peer_pid.return_value = peer
                with mock.patch.object(Path, "lstat", return_value=SimpleNamespace(st_reparse_tag=0x80000023)), \
                     mock.patch("windows_secure_store.Directory", return_value=directory), \
                     mock.patch.object(native, "UnixSocket", return_value=connection):
                    if peer == 42:
                        self.assertIs(native.connect(path, timeout=1, expected_pid=42), connection)
                        connection.close.assert_not_called()
                    else:
                        with self.assertRaisesRegex(TrustError, "different host PID"):
                            native.connect(path, timeout=1, expected_pid=42)
                        connection.close.assert_called_once()
                directory.close.assert_called_once()

    def test_address_bounds_and_no_native_peer_without_pid(self):
        from windows_host_socket import address, connect
        self.assertEqual(address("中文.sock")[2:].rstrip(b"\0"), "中文.sock".encode())
        for value in ("", "bad\0path", "a" * 108):
            with self.assertRaises(TrustError):
                address(value)
        with self.assertRaisesRegex(TrustError, "expected peer PID"):
            connect(Path('Z' ':/nonexistent'), timeout=1, expected_pid=None)

    def test_regular_file_is_not_a_control_endpoint(self):
        from windows_host_socket import connect
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary).resolve() / "not-a-socket"
            path.write_bytes(b"not an endpoint")
            with self.assertRaisesRegex(TrustError, "not an AF_UNIX"):
                connect(path, timeout=1, expected_pid=os.getpid())

    def test_query_only_process_handle_binds_current_user_and_lifetime(self):
        from windows_host_socket import Process
        with Process(os.getpid()) as process:
            self.assertEqual(process.identity["pid"], os.getpid())
            # A Windows venv redirector starts the base interpreter process.
            self.assertEqual(Path(process.identity["executable"]).resolve(), Path(sys._base_executable).resolve())
            process.verify()
        self.assertIsNone(process.handle)


@unittest.skipUnless(os.name == "nt" and os.environ.get("LIVE_WINDOWS_UNIX_HOST_CODEX"),
                     "Windows AF_UNIX listener fixture requires an IPC-capable test environment")
class WindowsNativeSocketHostTests(unittest.TestCase):
    def prepare_fixture(self):
        # Native sockaddr_un is bounded to 108 bytes, independent of MAX_PATH.
        destination = ROOT / ".sulde"
        destination.mkdir(exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="nh-", dir=destination)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.notifications = []
        original_loads = json.loads

        def observed_json(*args, **kwargs):
            value = original_loads(*args, **kwargs)
            if isinstance(value, dict) and value.get("method") in {"turn/completed", "hook/completed"}:
                self.notifications.append(value)
            return value

        # Observe genuine native events at the decoding boundary; leave their
        # values and the production client implementation untouched.
        self.enterContext(mock.patch("codex_hook_trust.json.loads", side_effect=observed_json))
        self.home, self.cwd = self.root / "c", self.root / "w"
        self.home.mkdir(mode=0o700)
        self.cwd.mkdir()
        self.config = self.home / "config.toml"
        self.marker = self.root / "observed.txt"
        self.hook = self.root / "hook.py"
        self.hook.write_text(
            "import json,sys\nfrom pathlib import Path\njson.load(sys.stdin)\n"
            "Path(sys.argv[1]).write_text(sys.argv[2],encoding='utf-8')\n"
            "print(json.dumps({'continue':False,'stopReason':'isolated hook fixture'}))\n", encoding="utf-8")
        self.config.write_text(
            'model_provider = "local_fixture"\nmodel = "fixture"\n'
            '[model_providers.local_fixture]\nname = "No external model"\n'
            'base_url = "http://127.0.0.1:9/v1"\nwire_api = "responses"\n'
            'request_max_retries = 0\nstream_max_retries = 0\n'
            '[features]\nhooks = true\n', encoding="utf-8")
    def setUp(self):
        self.prepare_fixture()
        from windows_secure_store import ensure_private_directory
        socket_directory = self.root / "s"
        # Native Codex's socket policy requires a protected user-only DACL,
        # not merely Python tempfile's Windows 0700 compatibility descriptor.
        private = ensure_private_directory(socket_directory)
        private.close()
        self.endpoint = socket_directory / "rpc.sock"
        env = dict(os.environ, CODEX_HOME=str(self.home), PYTHONDONTWRITEBYTECODE="1")
        from fixture_process_lifecycle import start_fixture_process, finish_fixture_process_group
        from execution_backend import _windows_job_for, _close_windows_handle
        log = self.root / "native.stderr"
        stderr = log.open("wb")
        self.addCleanup(stderr.close)
        self.process = start_fixture_process(
            [os.environ["LIVE_WINDOWS_UNIX_HOST_CODEX"], "app-server", "--listen", "unix://" + str(self.endpoint)],
            cwd=self.cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=stderr, creationflags=subprocess.CREATE_NO_WINDOW)
        job = _windows_job_for(self.process)

        def finish():
            if job is not None:
                self.assertTrue(_close_windows_handle(job))
            finish_fixture_process_group(self.process)
        self.addCleanup(finish)
        self.assertIsNotNone(job, "fixture host must have owned process-tree cleanup")
        deadline = time.monotonic() + 10
        while not self.endpoint.is_symlink() and not self.endpoint.exists() and self.process.poll() is None and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(self.endpoint.is_symlink() or self.endpoint.exists(),
            "native Windows control socket did not appear; exit=" + str(self.process.poll())
            + "; stderr=" + log.read_text(encoding="utf-8", errors="replace")[-4096:])

    def test_native_transport_checks_peer_pid_before_rpc(self):
        with self.assertRaisesRegex(TrustError, "different host PID"):
            HostClient(str(self.endpoint), timeout=3, expected_pid=os.getpid())
        with HostClient(str(self.endpoint), timeout=3, expected_pid=self.process.pid) as client:
            result = client.call("thread/loaded/list", {})
            self.assertEqual(result["data"], [])

    def client(self):
        return HostClient(str(self.endpoint), timeout=10, expected_pid=self.process.pid)

    def test_same_loaded_thread_runs_new_hook_after_empty_reload(self):
        with self.client() as client:
            def read_version():
                result = client.call("config/read", {"cwd": str(self.cwd), "includeLayers": True})
                return next(row["version"] for row in result["layers"]
                            if row["name"].get("type") == "user" and row["name"].get("file") == str(self.config))

            def hook(value, *, reload=True):
                command = subprocess.list2cmdline([sys.executable, "-I", "-B", str(self.hook), str(self.marker), value])
                edits = [{"keyPath": "hooks.UserPromptSubmit", "mergeStrategy": "replace",
                          "value": [{"hooks": [{"type": "command", "command": command}]}]}]
                client.call("config/batchWrite", {"filePath": str(self.config), "expectedVersion": read_version(),
                    "edits": edits, "reloadUserConfig": reload})
                inventory = client.call("hooks/list", {"cwds": [str(self.cwd)]})
                rows = [h for row in inventory["data"] for h in row["hooks"] if h["eventName"] == "userPromptSubmit"]
                self.assertEqual(len(rows), 1)
                return rows[0]

            def trust(row, *, reload):
                return client.call("config/batchWrite", {"filePath": str(self.config), "expectedVersion": read_version(),
                    "edits": [{"keyPath": "hooks.state." + json.dumps(row["key"]) + ".trusted_hash",
                               "mergeStrategy": "replace", "value": row["currentHash"]}], "reloadUserConfig": reload})

            trust(hook("old"), reload=True)
            inventory = client.call("hooks/list", {"cwds": [str(self.cwd)]})
            selected = [row for entry in inventory["data"] for row in entry["hooks"]
                        if row["eventName"] == "userPromptSubmit"]
            self.assertEqual([row["trustStatus"] for row in selected], ["trusted"])
            thread = client.call("thread/start", {"cwd": str(self.cwd), "approvalPolicy": "never",
                                                  "sandbox": "read-only"})["thread"]["id"]

            def turn(expected):
                self.marker.unlink(missing_ok=True)
                started = client.call("turn/start", {"threadId": thread,
                    "input": [{"type": "text", "text": "fixture only"}]})
                turn_id = started["turn"]["id"]
                deadline = time.monotonic() + 10
                completed = started["turn"].get("status") in {"completed", "interrupted"}
                while time.monotonic() < deadline:
                    # A deliberately stopped first prompt can have an empty
                    # rollout. Observe native completion instead of hydrating
                    # that unrelated on-disk thread-history projection.
                    client.call("thread/loaded/list", {})
                    completed = completed or any(row.get("method") == "turn/completed"
                        and row.get("params", {}).get("threadId") == thread
                        and row["params"].get("turn", {}).get("id") == turn_id
                        for row in self.notifications)
                    if completed and self.marker.exists():
                        break
                    time.sleep(.02)
                self.assertTrue(completed, "same native turn did not complete: " + json.dumps({
                    "started": started, "marker_present": self.marker.exists(),
                    "notifications": self.notifications[-5:]}, ensure_ascii=True)[:3500])
                self.assertTrue(self.marker.exists(), "native loaded-thread hook did not run")
                self.assertEqual(self.marker.read_text(encoding="utf-8"), expected)
                self.assertIsNone(self.process.poll(), "native host must not be replaced")
                self.assertIn(thread, client.call("thread/loaded/list", {})["data"])

            turn("old")
            # Change the on-disk command/trust without loading it into the thread.
            row = hook("new", reload=False)
            trust(row, reload=False)
            raw = self.config.read_bytes()
            acknowledged = client.call("config/batchWrite", {"filePath": str(self.config),
                "expectedVersion": read_version(), "edits": [], "reloadUserConfig": True})
            self.assertEqual(acknowledged["status"], "ok")
            self.assertEqual(self.config.read_bytes(), raw)
            turn("new")


@unittest.skipUnless(os.name == "nt" and os.environ.get("LIVE_CURRENT_HOST_CODEX"),
                     "explicit native CLI and disposable Windows host required")
class WindowsNativeHostTests(WindowsNativeSocketHostTests):
    """Same native runtime/loaded thread over stdio, not a replacement per RPC.

    MXC rejects AF_UNIX listener creation even with command network capability.
    Keep that transport fixture separate; this case proves the native runtime
    effect independently of the listener. Production transport has a separate
    read-only existing-daemon observation, not synthetic callback acceptance.
    """
    # Do not inherit the AF_UNIX listener fixture's class-level platform skip.
    __unittest_skip__ = False
    __unittest_skip_why__ = ""

    def setUp(self):
        self.prepare_fixture()
        from codex_hook_trust import NativeClient
        original = subprocess.Popen
        owner = {}

        def hidden(*args, **kwargs):
            # The owned factory must call the original constructor, not this
            # temporary NativeClient launch-boundary observation.
            with mock.patch("codex_hook_trust.subprocess.Popen", original):
                process, job = owned_windows_process(*args, **kwargs)
            owner["job"] = job
            return process

        with mock.patch("codex_hook_trust.subprocess.Popen", side_effect=hidden):
            self.native = NativeClient(os.environ["LIVE_CURRENT_HOST_CODEX"],
                environment=dict(os.environ, CODEX_HOME=str(self.home), PYTHONDONTWRITEBYTECODE="1"), timeout=10)
        self.process = self.native.process
        job = owner["job"]
        self.addCleanup(finish_windows_job, job)
        self.addCleanup(self.native.close)

    def client(self):
        return self.native

    @unittest.skip("kernel peer-PID transport has its own AF_UNIX case/read-only daemon observation")
    def test_native_transport_checks_peer_pid_before_rpc(self):
        pass
