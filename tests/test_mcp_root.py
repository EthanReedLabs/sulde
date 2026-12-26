"""Project-independent discovery and explicit, query-only transport recovery."""
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest import mock

from tests import test_mcp_connection as fixtures

ROOT = fixtures.ROOT


class RootTests(unittest.TestCase):
    setUp = fixtures.ConnectionTests.setUp
    describe = fixtures.ConnectionTests.describe

    def call(self, action, operation, root):
        return self.server["engineering_tool"](action, {"operation": operation, "root": root})

    def error_value(self, result):
        self.assertTrue(result["isError"])
        text = result["content"][0]["text"]
        self.assertTrue(text.startswith("{"), "structured query recovery not implemented")
        return json.loads(text)

    def test_normal_controls(self):
        (self.root / "app.py").write_text("def request(timeout=5): return timeout\n", encoding="utf-8")
        rootless = self.describe()
        configured = self.call("query", "describe", str(self.root))
        self.assertFalse(configured.get("isError"), configured)
        self.assertEqual(json.loads(configured["content"][0]["text"])["payload"], rootless)
        query = self.server["engineering_tool"]("query", {"operation": "diagnosis", "root": str(self.root),
                                                        "parameters": {"paths": ["app.py"]}})
        self.assertFalse(query.get("isError"), query)
        self.assertEqual(json.loads(query["content"][0]["text"])["payload"]["status"], "located")
        record = self.call("record", "requirements", str(self.root))
        self.assertEqual(json.loads(record["content"][0]["text"])["payload"]["reason"], "task_mapping_missing")
        self.assertEqual(list(self.home.iterdir()), [])

    def test_describe_does_not_need_project_configuration_or_project_reads(self):
        expected = self.describe()
        absent = str(self.root / "not an existing project")
        args = {"operation": "describe", "root": absent}
        original = dict(args)
        # Faults at the external configuration boundary; no product substitution.
        for configured in ("", "[]", "{broken", "{}", "[7]", '["unrelated"]'):
            with self.subTest(configured=configured), mock.patch.dict(os.environ, {"SULDE_ENGINEERING_ROOTS": configured}):
                result = self.server["engineering_tool"]("query", args)
                self.assertFalse(result.get("isError"), result)
                self.assertEqual(json.loads(result["content"][0]["text"])["payload"], expected)
        self.assertEqual(args, original)
        self.assertFalse(Path(absent).exists())
        self.assertEqual(list(self.home.iterdir()), [])

    def test_invalid_requests_are_not_discovery(self):
        for args in ({"operation": "describe", "root": 7}, {"operation": "describe", "root": ""},
                     {"operation": "describe", "root": "x\0y"}, {"operation": "describe", "parameters": []},
                     {"operation": "describe", "extra": True}, {"operation": "unsupported"}):
            with self.subTest(args=args):
                self.assertTrue(self.server["engineering_tool"]("query", args)["isError"])
        self.assertTrue(self.call("record", "describe", str(self.root))["isError"])

    def test_project_error_is_explicit_without_scanning_or_replaying(self):
        requested = str(self.root / "private project")
        globals_ = self.server["engineering_tool"].__globals__
        with mock.patch.dict(globals_, {"connection_observation": mock.Mock(side_effect=AssertionError("deployment scan"))}):
            result = self.call("query", "diagnosis", requested)
        value = self.error_value(result)
        self.assertEqual(value["reason"], "project_root_not_configured")
        self.assertEqual(value["operation"], "diagnosis")
        self.assertEqual(value["recovery"], "authorized-read-only-cli-or-source")
        self.assertEqual(value["read_only_cli_argv"], [str(self.home / "bin/sulde-kb-mcp"), "--engineering-query"])
        self.assertFalse(value["persisted"])
        self.assertFalse(value["business_authority"])
        self.assertFalse(value["automatic_replay"])
        self.assertNotIn(requested, json.dumps(result))
        self.assertFalse(Path(requested).exists())
        self.assertEqual(list(self.home.iterdir()), [])

    def test_bad_configuration_and_missing_launcher_keep_the_error(self):
        failing = mock.Mock(side_effect=OSError("private data"))
        for config in ("{broken", "{}", "[7]"):
            with self.subTest(config=config), mock.patch.dict(os.environ, {"SULDE_ENGINEERING_ROOTS": config}), \
                    mock.patch("sulde_paths.launcher_home", failing), \
                    mock.patch("sulde.paths.launcher_home", failing), \
                    mock.patch.dict(self.server["engineering_tool"].__globals__, {"launcher_home": failing}):
                result = self.call("query", "context", str(self.root))
                value = self.error_value(result)
                self.assertEqual(value["reason"], "engineering_root_configuration_unavailable")
                self.assertEqual(value["read_only_cli_argv"], [])
                self.assertNotIn("private data", json.dumps(value))
                self.assertNotIn(str(self.root), json.dumps(value))
        self.assertEqual(list(self.home.iterdir()), [])

    def test_record_root_failure_does_not_offer_a_fallback(self):
        from engineering_contract import RECORD_OPERATIONS
        for config in ("[]", "{broken"):
            with mock.patch.dict(os.environ, {"SULDE_ENGINEERING_ROOTS": config}):
                for operation in RECORD_OPERATIONS:
                    with self.subTest(config=config, operation=operation):
                        result = self.call("record", operation, str(self.root))
                        self.assertEqual(result, self.server["tool_error"](
                            "project root not explicitly configured for this server" if config == "[]"
                            else "engineering root configuration unavailable"))
        self.assertEqual(list(self.home.iterdir()), [])


class RootEntryTests(unittest.TestCase):
    setUp = fixtures.EntryTests.setUp
    invoke = fixtures.EntryTests.invoke

    def exchange(self, operations):
        requests = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "root-routing", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"}]
        requests.extend({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {
            "name": name, "arguments": args}} for i, (name, args) in enumerate(operations, 2))
        requests.append({"jsonrpc": "2.0", "id": len(operations) + 2, "method": "ping"})
        done = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/kb/kb-mcp"),
            "--engineering-python", sys.executable], input="".join(json.dumps(r) + "\n" for r in requests),
            env=self.env, text=True, encoding="utf-8", errors='replace', capture_output=True, timeout=8)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stderr, "")
        replies = [json.loads(line) for line in done.stdout.splitlines()]
        self.assertEqual([r["id"] for r in replies], list(range(1, len(operations) + 3)))
        self.assertEqual(replies[-1]["result"], {})
        return [r["result"] for r in replies[1:-1]]

    def test_normal_stdio_control(self):
        rows = self.exchange([("engineering_query", {"operation": "describe", "root": str(self.project)}),
            ("engineering_query", {"operation": "diagnosis", "root": str(self.project), "parameters": {"paths": ["client.py"]}})])
        self.assertTrue(all(not r.get("isError") for r in rows), rows)
        self.assertEqual(json.loads(rows[1]["content"][0]["text"])["payload"]["status"], "located")

    def test_unconfigured_read_then_explicit_cli_and_same_server_recovery(self):
        self.env["SULDE_ENGINEERING_ROOTS"] = "[]"
        before = (self.project / "client.py").read_bytes()
        rows = self.exchange([("engineering_query", {"operation": "describe", "root": str(self.project)}),
            ("engineering_query", {"operation": "diagnosis", "root": str(self.project), "parameters": {"paths": ["client.py"]}}),
            ("engineering_record", {"operation": "requirements", "root": str(self.project)}),
            ("engineering_query", {"operation": "describe"})])
        self.assertFalse(rows[0].get("isError"), rows[0])
        self.assertTrue(rows[1]["isError"])
        self.assertEqual(json.loads(rows[1]["content"][0]["text"])["reason"], "project_root_not_configured")
        self.assertTrue(rows[2]["isError"])
        self.assertNotIn("--engineering-query", json.dumps(rows[2]))
        self.assertFalse(rows[3].get("isError"), rows[3])
        # The test caller explicitly chooses a separate authorized local read.
        cli = self.invoke("--engineering-python", sys.executable, "--engineering-query", "diagnosis",
                          "--root", str(self.project), "--input-json", '{"paths":["client.py"]}')
        self.assertEqual(cli.returncode, 0, cli.stderr)
        self.assertEqual(json.loads(cli.stdout)["payload"]["status"], "located")
        self.assertEqual(self.env["SULDE_ENGINEERING_ROOTS"], "[]")
        self.assertEqual((self.project / "client.py").read_bytes(), before)
        self.assertEqual([p.name for p in self.project.iterdir()], ["client.py"])
        self.assertEqual(list(self.home.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
