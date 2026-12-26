"""D08 normal controls and external-input injection; no model or production state."""
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(os.environ.get("SULDE_D08_SOURCE_ROOT", str(Path(__file__).resolve().parents[1]))).resolve()
sys.path.insert(0, str(ROOT / "scripts/kb"))
from engineering_contract import QUERY_OPERATIONS, RECORD_OPERATIONS


def encoded(row):
    return (json.dumps(row, ensure_ascii=True) + "\n").encode("utf-8")


def call(request_id, name="engineering_query", **arguments):
    return {"jsonrpc": "2.0", "id": request_id, "method": "tools/call",
            "params": {"name": name, "arguments": arguments}}


class ProtocolClosureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        (self.root / "app.py").write_text("def value():\n    return 7\n", encoding="utf-8")
        self.env = {**os.environ, "PYTHONPATH": "", "PYTHONDONTWRITEBYTECODE": "1",
                    "SULDE_HOME": str(self.root / "missing-home"),
                    "SULDE_KB_HOME": str(self.root / "missing-kb"),
                    "SULDE_LAUNCHER_HOME": "",
                    "SULDE_ENGINEERING_ROOTS": json.dumps([str(self.root)]),
                    "SULDE_MCP_OBSERVE_INITIALIZE": "0"}

    def handshake(self, client="unbranded-client"):
        return encoded({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2024-11-05", "capabilities": {},
            "clientInfo": {"name": client, "version": "1"}}}) + encoded({
                "jsonrpc": "2.0", "method": "notifications/initialized"})

    def rpc(self, tail, *, client="unbranded-client"):
        done = subprocess.run([sys.executable, "-S", "-B", str(ROOT / "scripts/kb/kb-mcp"),
            "--engineering-python", sys.executable], input=self.handshake(client) + tail,
            env=self.env, cwd=self.root, capture_output=True, timeout=10)
        self.assertEqual(done.returncode, 0, (done.stdout + done.stderr).decode("utf-8", errors="replace"))
        rows = [json.loads(line) for line in done.stdout.splitlines()]
        self.assertEqual(rows[0]["result"]["protocolVersion"], "2024-11-05")
        return rows[1:], done

    def cli(self, operation="describe", parameters=None):
        done = subprocess.run([sys.executable, "-S", "-B", str(ROOT / "scripts/kb/engineering_entry.py"),
            "query", operation, "--root", str(self.root), "--input-json", json.dumps(parameters or {})],
            env=self.env, cwd=self.root, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return json.loads(done.stdout)

    def test_normal_cli_mcp_no_dependencies_and_no_writes(self):
        before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in self.root.iterdir()}
        direct = self.cli()
        rows, _ = self.rpc(encoded(call(2, operation="describe")) + encoded(call(
            3, operation="context", root=str(self.root), parameters={"paths": ["app.py"]})))
        observed = json.loads(rows[0]["result"]["content"][0]["text"])
        connection = observed["payload"].pop("connection")
        # Compare every core field; independently assert the MCP-only observation.
        self.assertEqual(observed, direct)
        sources = {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in (
            "tools/kb-mcp/server.py", "scripts/kb/engineering_entry.py", "scripts/kb/engineering_contract.py",
            "scripts/kb/platform_runtime.py")}
        self.assertEqual(connection, {
            "scope": "mcp-startup-and-installed-engineering-sources", "source_state": "unknown",
            "started_source_sha256": hashlib.sha256(json.dumps(
                sources, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
            "installed_source_sha256": None, "host_catalog": "unverified",
            "automatic_reconnect": False, "automatic_replay": False,
            "refresh": "host_scoped_reconnect_and_rediscover_if_supported",
            "read_only_cli_argv": [str(self.root / "missing-kb/bin/sulde-kb-mcp"), "--engineering-query"],
        })
        context = json.loads(rows[1]["result"]["content"][0]["text"])["payload"]
        self.assertEqual(context["entries"]["app.py"]["definitions"][0]["name"], "value")
        self.assertEqual(before, {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in self.root.iterdir()})

    def test_capability_dimensions_do_not_assert_host_or_agent_verification(self):
        view = self.cli()
        payload = view["payload"]
        self.assertEqual(payload["operations"]["query"]["describe"], "available")
        profiles = payload["capabilities"]
        self.assertEqual(profiles["engineering_query"]["support"], "supported")
        self.assertEqual(profiles["engineering_query"]["availability"], "ready")
        self.assertEqual(profiles["managed_cli"]["availability"], "unavailable")
        self.assertEqual(profiles["generic_memory_annotation"]["support"], "unsupported")
        self.assertEqual(payload["observed_identity"], {"host": "unknown", "model": "unknown"})
        for profile in profiles.values():
            self.assertIn(profile["support"], {"supported", "unsupported", "unknown"})
            self.assertIn(profile["availability"], {"ready", "unavailable", "degraded"})
            self.assertEqual(profile["evidence_level"], "declared")
            self.assertEqual(profile["source_sha256"], view["producer"]["code_sha256"])
        self.assertFalse(payload["agent_behavior_verified"])

    def test_mcp_declares_same_operation_enums_and_effects_as_cli(self):
        rows, _ = self.rpc(encoded({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}))
        tools = {tool["name"]: tool for tool in rows[0]["result"]["tools"]}
        for action, operations in (("query", QUERY_OPERATIONS), ("record", RECORD_OPERATIONS)):
            tool = tools["engineering_" + action]
            self.assertEqual(tool["inputSchema"]["properties"]["operation"]["enum"], list(operations))
        self.assertIn("read-only", tools["engineering_query"]["description"])
        self.assertIn("writes", tools["engineering_record"]["description"])
        self.assertIn("kb_search", tools)

    def test_invalid_utf8_is_bounded_and_next_request_survives(self):
        rows, done = self.rpc(b"\xff\xfe\n" + encoded(call(2, operation="describe")))
        self.assertEqual(rows[0]["error"]["code"], -32700)
        self.assertFalse(rows[1]["result"]["isError"])
        self.assertNotIn(b"Traceback", done.stderr)

    def test_excessive_json_nesting_is_bounded_and_next_request_survives(self):
        rows, done = self.rpc(b"[" * 1200 + b"0" + b"]" * 1200 + b"\n" + encoded(call(2, operation="describe")))
        self.assertEqual(rows[0]["error"]["code"], -32700)
        self.assertFalse(rows[1]["result"]["isError"])
        self.assertNotIn(b"Traceback", done.stderr)

    def test_brackets_and_escaped_quotes_in_strings_do_not_count_as_nesting(self):
        message = {"jsonrpc": "2.0", "id": 9, "method": "ping",
                   "params": {"text": '[{\\"}]' * 1500}}
        rows, done = self.rpc(encoded(message) + encoded(call(2, operation="describe")))
        self.assertEqual(rows[0], {"jsonrpc": "2.0", "id": 9, "result": {}})
        self.assertFalse(rows[1]["result"]["isError"])
        self.assertNotIn(b"Traceback", done.stderr)

    def test_unpaired_unicode_surrogate_is_not_echoed_or_fatal(self):
        rows, done = self.rpc(encoded({"jsonrpc": "2.0", "id": "\ud800", "method": "ping"})
                              + encoded(call(2, operation="describe")))
        self.assertEqual(rows[0]["error"]["code"], -32600)
        self.assertIsNone(rows[0]["id"])
        self.assertFalse(rows[1]["result"]["isError"])
        self.assertNotIn(b"Traceback", done.stderr)

    def test_invalid_version_preserves_valid_error_correlation(self):
        identities = ["request-2", 3, None]
        rows, _ = self.rpc(b"".join(encoded({"jsonrpc": "bad", "id": identity,
            "method": "ping"}) for identity in identities) + encoded(call(4, operation="describe")))
        self.assertEqual([row["id"] for row in rows[:-1]], identities)
        self.assertEqual([row["error"]["code"] for row in rows[:-1]], [-32600] * len(identities))
        self.assertFalse(rows[-1]["result"]["isError"])

    def test_invalid_version_does_not_echo_invalid_id(self):
        secret = "private-probe-sentinel"
        identities = [{"secret": secret}, [secret], True, 1.5]
        rows, done = self.rpc(b"".join(encoded({"jsonrpc": "bad", "id": identity,
            "method": "ping"}) for identity in identities) + encoded(call(2, operation="describe")))
        self.assertEqual([row["id"] for row in rows[:-1]], [None] * len(identities))
        self.assertEqual([row["error"]["code"] for row in rows[:-1]], [-32600] * len(identities))
        self.assertFalse(rows[-1]["result"]["isError"])
        self.assertNotIn(secret.encode("utf-8"), done.stdout + done.stderr)

    def test_nested_invalid_id_cannot_break_error_serialization(self):
        depths = list(range(sys.getrecursionlimit() - 20, sys.getrecursionlimit() + 1))
        frames = b""
        for depth in depths:
            frames += (b'{"jsonrpc":"bad","id":' + b"[" * depth + b"0" + b"]" * depth
                       + b',"method":"ping"}\n')
            frames += encoded({"jsonrpc": "2.0", "id": depth, "method": "ping"})
        rows, done = self.rpc(frames)
        self.assertEqual(len(rows), 2 * len(depths))
        for index, depth in enumerate(depths):
            self.assertIsNone(rows[2 * index]["id"])
            self.assertIn(rows[2 * index]["error"]["code"], {-32600, -32700})
            self.assertEqual(rows[2 * index + 1], {"jsonrpc": "2.0", "id": depth, "result": {}})
        self.assertNotIn(b"Traceback", done.stderr)

    def test_oversized_invalid_json_and_unknown_method_recover(self):
        rows, _ = self.rpc(b"x" * 65537 + b"\nnot-json\n" + encoded({
            "jsonrpc": "2.0", "id": 2, "method": "not-supported"}) + encoded(call(3, operation="describe")))
        self.assertEqual([r["error"]["code"] for r in rows[:3]], [-32600, -32700, -32601])
        self.assertFalse(rows[3]["result"]["isError"])

    def test_unterminated_message_is_not_executed(self):
        rows, _ = self.rpc(encoded(call(2, operation="describe")).rstrip(b"\n"))
        self.assertEqual(rows[0]["error"]["code"], -32700)
        self.assertIsNone(rows[0]["id"])

    def test_invalid_engineering_arguments_and_unknown_tools_are_protocol_errors(self):
        secret = "/private/example/secret-test-value"
        bad = [call(2, operation=[]), call(3, operation="context", root=17),
               call(4, operation="describe", parameters=[]), call(5, operation="invented"),
               call(6, name=secret), call(7, operation="describe", **{"unexpected": secret})]
        rows, done = self.rpc(b"".join(encoded(row) for row in bad) + encoded(call(8, operation="describe")))
        self.assertEqual([row["error"]["code"] for row in rows[:-1]], [-32602] * len(bad))
        self.assertFalse(rows[-1]["result"]["isError"])
        self.assertNotIn(secret.encode("utf-8"), done.stdout + done.stderr)

    def test_missing_kb_operation_does_not_break_independent_engineering(self):
        rows, _ = self.rpc(encoded(call(2, name="kb_search", query="missing fixture"))
                            + encoded(call(3, operation="describe")))
        self.assertTrue("error" in rows[0] or rows[0].get("result", {}).get("isError"))
        self.assertFalse(rows[1]["result"]["isError"])

    def test_declared_client_brand_never_becomes_observed_host(self):
        server = runpy.run_path(str(ROOT / "tools/kb-mcp/server.py"))
        observe = mock.Mock()
        callback = server["_observe_initialize"]
        message = {"params": {"clientInfo": {"name": "codex-claimed-client"}}}
        with mock.patch.dict(callback.__globals__, {"record_observation": observe}):
            with mock.patch.dict(os.environ, {"SULDE_HOST_PROVIDER": ""}):
                callback(message)
            self.assertFalse(observe.called)
            with mock.patch.dict(os.environ, {"SULDE_HOST_PROVIDER": "codex"}):
                callback(message)
            self.assertEqual(observe.call_count, 1)
            self.assertEqual(observe.call_args.kwargs["provider"], "codex")


if __name__ == "__main__":
    unittest.main()
