"""Protocol-boundary injection with actual Unix sockets, no model/host launch."""
import base64
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import socket
import struct
import sys
import subprocess
import tempfile
import threading
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts/release"))
from codex_host_client import HostClient, LIMIT
from codex_hook_trust import TrustError


def read(sock, size):
    data = b""
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise EOFError()
        data += chunk
    return data


def frame(sock):
    a, b = read(sock, 2)
    assert b & 128, "client frames must be masked"
    size = b & 127
    if size == 126:
        size = struct.unpack("!H", read(sock, 2))[0]
    elif size == 127:
        size = struct.unpack("!Q", read(sock, 8))[0]
    mask, raw = read(sock, 4), read(sock, size)
    return a & 15, bytes(v ^ mask[i % 4] for i, v in enumerate(raw))


def send(sock, value):
    raw = json.dumps(value).encode()
    header = bytes([129, len(raw)]) if len(raw) < 126 else b"\x81\x7e" + struct.pack("!H", len(raw))
    sock.sendall(header + raw)


@contextmanager
def server(reply, *, bad_handshake=False):
    with tempfile.TemporaryDirectory(prefix="sulde-ws-", dir="/tmp") as temp:
        path = str(Path(temp).resolve() / "rpc.sock")
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(path)
        listener.listen(1)
        errors = []
        def run():
            try:
                with listener.accept()[0] as sock:
                    sock.settimeout(3)
                    header = b""
                    while not header.endswith(b"\r\n\r\n"):
                        header += read(sock, 1)
                    nonce = next(line.split(":", 1)[1].strip() for line in header.decode().splitlines() if line.startswith("Sec-WebSocket-Key:"))
                    accept = base64.b64encode(hashlib.sha1((nonce + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
                    sock.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: " + ("bad" if bad_handshake else accept) + "\r\n\r\n").encode())
                    if bad_handshake:
                        return
                    init = json.loads(frame(sock)[1])
                    send(sock, {"id": init["id"], "result": {}})
                    assert json.loads(frame(sock)[1])["method"] == "initialized"
                    request = json.loads(frame(sock)[1])
                    reply(sock, request)
            except (ConnectionResetError, BrokenPipeError, EOFError):
                pass
            except BaseException as error:
                errors.append(error)
        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        try:
            yield path
        finally:
            worker.join(4)
            listener.close()
            if worker.is_alive():
                raise AssertionError("fixture worker failed to terminate")
            if errors:
                raise errors[0]


@unittest.skipUnless(os.name == "posix", "POSIX Unix-socket host client; no Windows transport")
class HostClientTests(unittest.TestCase):
    def test_fragmented_response_and_ping(self):
        def reply(sock, req):
            raw = json.dumps({"id": req["id"], "result": {"data": ["loaded"]}}).encode()
            a, b = raw[:10], raw[10:]
            sock.sendall(bytes([1, len(a)]) + a + b"\x89\x01p" + bytes([128, len(b)]) + b)
            self.assertEqual(frame(sock), (10, b"p"))
        with server(reply) as path, HostClient(path) as client:
            self.assertEqual(client.call("thread/loaded/list", {}), {"data": ["loaded"]})

    def test_server_approval_is_never_answered(self):
        def reply(sock, req):
            send(sock, {"id": 99, "method": "item/commandExecution/requestApproval", "params": {}})
            self.assertEqual(sock.recv(1), b"")
        with server(reply) as path:
            with self.assertRaisesRegex(TrustError, "no automatic answer"), HostClient(path) as client:
                client.call("hooks/list", {})

    def test_bad_handshake(self):
        with server(lambda *_: None, bad_handshake=True) as path, self.assertRaises(TrustError):
            HostClient(path)

    def test_closed_malformed_and_oversize_responses(self):
        for payload in (b"\x88\x00", b"\x81\x02[]", b"\x81\x7f" + struct.pack("!Q", LIMIT + 1)):
            with self.subTest(payload=payload), server(lambda s, r: s.sendall(payload)) as path:
                with self.assertRaises(TrustError), HostClient(path) as client:
                    client.call("hooks/list", {})

    def test_non_socket_and_alias_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            p = Path(temp).resolve() / "file"
            p.write_text("not a socket", encoding="utf-8")
            with self.assertRaises(TrustError):
                HostClient(str(p))
        with server(lambda *_: None) as path:
            alias = Path(path).parent / "alias"
            alias.symlink_to(path)
            with self.assertRaises(TrustError):
                HostClient(str(alias))
            # Release the fixture's accept without sending a request.
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.connect(path)


@unittest.skipUnless(os.name == "posix" and os.environ.get("LIVE_CURRENT_HOST_CODEX"),
                     "POSIX and explicit isolated native CLI required")
class NativeHostClientTests(unittest.TestCase):
    def test_existing_native_unix_host_empty_reload(self):
        from fixture_process_lifecycle import start_fixture_process, finish_fixture_process_group
        from current_host_migration import reload_host, assert_quiet
        with tempfile.TemporaryDirectory(prefix="sulde-native-ws-", dir="/tmp") as temp:
            root = Path(temp).resolve()
            home, cwd, path = root / "codex", root / "workspace", root / "host.sock"
            home.mkdir()
            cwd.mkdir()
            config = home / "config.toml"
            config.write_text("# isolated native reload\n[features]\nhooks = true\n", encoding="utf-8")
            original = config.read_bytes()
            env = {"HOME": str(root), "CODEX_HOME": str(home), "PATH": os.environ["PATH"],
                   "TMPDIR": str(root), "PYTHONDONTWRITEBYTECODE": "1"}
            process = start_fixture_process([os.environ["LIVE_CURRENT_HOST_CODEX"], "app-server", "--listen", "unix://" + str(path)],
                env=env, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                deadline = time.monotonic() + 10
                while not path.exists() and process.poll() is None and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertTrue(path.exists(), "native Unix socket did not appear")
                # Native Codex publishes the requested endpoint as an alias
                # to its owned canonical socket. Bind that observed target.
                path = path.resolve(strict=True)
                with HostClient(str(path)) as client:
                    thread = client.call("thread/start", {"cwd": str(cwd), "approvalPolicy": "never", "sandbox": "read-only"})["thread"]["id"]
                    plan = {"codex_home": str(home), "current_host": {"socket": str(path), "thread_id": thread}}
                    self.assertEqual(assert_quiet(plan)["status"], "quiet_except_executing_thread")
                    result = reload_host(plan, cwd=cwd)
                    self.assertEqual(result["status"], "native_reload_acknowledged")
                    self.assertEqual(result["live_execution"], "unobserved")
                    self.assertEqual(result["hooks"], [])
                    self.assertEqual(config.read_bytes(), original)
            finally:
                finish_fixture_process_group(process)


@unittest.skipUnless(os.name == "nt", "Windows fixture routing regression")
class WindowsFixtureRoutingTests(unittest.TestCase):
    def test_posix_socket_case_is_skipped_before_io_with_bounded_child(self):
        # A regression must fail within seconds, not spin through tempfile's
        # Windows PermissionError retries against a hardcoded /tmp directory.
        code = (
            "import faulthandler,json,sys,unittest;"
            "faulthandler.dump_traceback_later(3,exit=True);"
            "sys.path.insert(0,sys.argv[1]);"
            "suite=unittest.defaultTestLoader.loadTestsFromName("
            "'tests.test_codex_host_client.HostClientTests.test_bad_handshake');"
            "result=unittest.TextTestRunner().run(suite);"
            "faulthandler.cancel_dump_traceback_later();"
            "print(json.dumps({'run':result.testsRun,'skipped':len(result.skipped),"
            "'successful':result.wasSuccessful()}))"
        )
        completed = subprocess.run(
            [sys.executable, "-I", "-B", "-c", code, str(Path(__file__).resolve().parents[1])],
            capture_output=True, text=True, encoding="utf-8", timeout=10, check=False,
            errors="replace",
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(completed.stdout), {"run": 1, "skipped": 1, "successful": True})


if __name__ == "__main__":
    unittest.main()
