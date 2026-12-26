"""Real socket controls for the canary provider, with no Codex or model call."""
from contextlib import contextmanager
import http.client
import http.server
import json
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/release"))
from native_advisory_canary import NativeCanary, NativeCanaryError


class NativeCanaryHTTPTests(unittest.TestCase):
    @contextmanager
    def running_host(self, *, timeout=2):
        with tempfile.TemporaryDirectory(prefix="canary-http-") as temporary:
            isolated = Path(temporary).resolve() / "isolated"
            workspace = isolated / "workspace"
            workspace.mkdir(parents=True)
            host = NativeCanary("not-started", workspace, {
                "SULDE_HOME": str(isolated / "sulde-home"), "CODEX_HOME": str(isolated / "codex-home")})
            host.deadline = time.monotonic() + timeout
            host.advice_delivery = []
            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), host.response_handler())
            server.daemon_threads = True
            worker = threading.Thread(target=lambda: server.serve_forever(poll_interval=.01), daemon=True)
            worker.start()
            host._http_started = True
            primary = None
            try:
                yield host, server
            except BaseException as error:
                primary = error
                raise
            finally:
                host._cleanup(server, worker, primary)
            self.assertFalse(worker.is_alive())
            self.assertFalse(host._connections)
            self.assertFalse(host._workers)

    def wait_for(self, predicate):
        deadline = time.monotonic() + 2
        while not predicate():
            if time.monotonic() >= deadline:
                self.fail("real HTTP boundary did not reach the expected state")
            time.sleep(.005)

    def request(self, server):
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
        try:
            connection.request("POST", "/v1/responses", json.dumps({"tools": [{"name": "exec_command"}]}))
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def item(self, body):
        events = [json.loads(line[6:]) for line in body.decode().splitlines() if line.startswith("data: ")]
        completed = next(row for row in events if row["type"] == "response.completed")
        return completed["response"]["output"][0]

    def partial_request(self, server):
        connection = socket.create_connection(("127.0.0.1", server.server_port), timeout=3)
        body = json.dumps({"tools": [{"name": "exec_command"}]}).encode()
        header = (f"POST /v1/responses HTTP/1.1\r\nHost: localhost\r\n"
                  f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n").encode()
        connection.sendall(header + body[:3])
        return connection, body[3:]

    def test_complete_requests_and_following_sequence_keep_distinct_ids(self):
        with self.running_host() as (host, server):
            seen = []
            for _ in range(2):
                with host.provider_sequence(["printf normal"]):
                    status, body = self.request(server)
                    self.assertEqual(status, 200)
                    item = self.item(body)
                    self.assertEqual(item["call_id"], host.last_call_ids[0])
                    seen.append(item["call_id"])
                    status, body = self.request(server)
                    self.assertEqual(status, 200)
                    self.assertEqual(self.item(body)["type"], "message")
            self.assertEqual(len(set(seen)), 2)
            self.assertEqual(len(host.calls), 4)

    def test_partial_body_rejects_concurrent_request_without_consuming_a_response(self):
        with self.running_host() as (host, server):
            with host.provider_sequence(["printf held"]):
                connection, rest = self.partial_request(server)
                try:
                    self.wait_for(host._provider_lock.locked)
                    status, _body = self.request(server)
                    self.assertEqual(status, 409)
                    self.assertEqual(host.calls, [])
                    self.assertEqual(host._provider_index, 0)
                    connection.sendall(rest)
                    response = http.client.HTTPResponse(connection)
                    response.begin()
                    self.assertEqual(response.status, 200)
                    self.assertEqual(self.item(response.read())["call_id"], host.last_call_ids[0])
                    response.close()
                    status, body = self.request(server)
                    self.assertEqual(status, 200)
                    self.assertEqual(self.item(body)["type"], "message")
                finally:
                    connection.close()
            self.assertEqual(len(host.calls), 2)

    def test_incomplete_body_times_out_records_error_and_releases_connection(self):
        with self.running_host(timeout=.5) as (host, server):
            started = time.monotonic()
            with self.assertRaisesRegex(NativeCanaryError, "exact canary sequence"):
                with host.provider_sequence(["printf never supplied"]):
                    connection, _rest = self.partial_request(server)
                    try:
                        self.wait_for(host._provider_lock.locked)
                        response = http.client.HTTPResponse(connection)
                        response.begin()
                        self.assertEqual(response.status, 422)
                        response.read()
                        response.close()
                        self.wait_for(lambda: not host._provider_lock.locked())
                        self.wait_for(lambda: not host._connections)
                        self.assertIsInstance(host.fixture_error, TimeoutError)
                        self.assertEqual(host.calls, [])
                        self.assertEqual(host._provider_index, 0)
                        self.assertLess(time.monotonic() - started, 2.5)
                    finally:
                        connection.close()


if __name__ == "__main__":
    unittest.main()
