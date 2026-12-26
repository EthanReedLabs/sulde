"""Fresh CLI/MCP/Hook entries and managed stdin, not real Agent adherence."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/kb"))


class DiagnosticEntryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="diagnostic-entry-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root = self.base / "project"
        self.root.mkdir()
        (self.root / "client.py").write_text("def request(timeout=5):\n    return timeout\n", encoding="utf-8")
        (self.root / "ui.py").write_text("from client import request\ndef display():\n    return request()\n", encoding="utf-8")
        self.env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": "",
            "SULDE_HOME": str(self.base / "home"), "SULDE_KB_HOME": str(self.base / "kb"),
            "SULDE_ENGINEERING_ROOTS": json.dumps([str(self.root)]), "SULDE_MCP_OBSERVE_INITIALIZE": "0"}

    def command(self, relative, *args, stdin=None):
        result = subprocess.run([sys.executable, "-B", str(ROOT / relative), *args], env=self.env,
            input=stdin, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def test_cli_mcp_share_source_identity_without_mapping(self):
        params = {"paths": ["client.py"]}
        cli = self.command("scripts/kb/engineering_entry.py", "query", "diagnosis", "--root", str(self.root),
                           "--input-json", json.dumps(params))
        view = json.loads(cli.stdout)
        self.assertEqual(view["payload"]["status"], "located")
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "engineering_query", "arguments": {"operation": "diagnosis", "root": str(self.root), "parameters": params}}},
        ]
        mcp = self.command("tools/kb-mcp/server.py", stdin="".join(json.dumps(row) + "\n" for row in requests))
        replies = [json.loads(line) for line in mcp.stdout.splitlines()]
        tools = replies[1]["result"]["tools"]
        schema = next(tool for tool in tools if tool["name"] == "engineering_query")
        self.assertIn("diagnosis", schema["inputSchema"]["properties"]["operation"]["enum"])
        received = json.loads(replies[2]["result"]["content"][0]["text"])
        self.assertEqual(view["payload"]["observation_id"], received["payload"]["observation_id"])
        self.assertEqual(sorted(p.name for p in self.base.iterdir()), ["project"])

    def test_two_prompt_adapters_deliver_before_tool_without_control_fields(self):
        payload = {"session_id": "task-a", "cwd": str(self.root), "prompt": "修复请求超时后一直无法继续的问题"}
        codex = self.command("scripts/kb/guardian_advisory.py", "UserPromptSubmit", stdin=json.dumps(payload))
        value = json.loads(codex.stdout)
        self.assertEqual(set(value), {"hookSpecificOutput"})
        self.assertEqual(set(value["hookSpecificOutput"]), {"hookEventName", "additionalContext"})
        self.assertIn("第一次修改前", value["hookSpecificOutput"]["additionalContext"])
        self.assertIn("query diagnosis", codex.stdout)
        claude = self.command("hooks/user_prompt_submit.py", stdin=json.dumps(payload))
        self.assertIn("第一次修改前", claude.stdout)
        self.assertIn("query diagnosis", claude.stdout)
        self.assertNotIn("permissionDecision", codex.stdout + claude.stdout)
        # Existing advisory metadata is allowed, but raw prompt/source is never recorded.
        records = (self.base / "kb/advisory/observations.jsonl").read_text(encoding="utf-8")
        self.assertNotIn(payload["prompt"], records)
        self.assertNotIn("timeout", records)

    def test_large_non_git_seed_via_cli_and_same_mcp_after_failed_request(self):
        noise = self.root / "unrelated"
        noise.mkdir()
        for index in range(1100):
            (noise / f"entry-{index}.bin").write_bytes(b"irrelevant")
        params = {"paths": ["client.py"], "symbols": ["request"]}
        cli = self.command("scripts/kb/engineering_entry.py", "query", "diagnosis", "--root", str(self.root),
                           "--input-json", json.dumps(params))
        view = json.loads(cli.stdout)["payload"]
        self.assertEqual(view["status"], "located")
        self.assertFalse(view["inventory_complete"])
        self.assertEqual(view["relations"], [])
        self.assertEqual(set(view["sources"]), {"client.py"})
        requests = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}}]
        requests.append({"jsonrpc": "2.0", "method": "notifications/initialized"})
        for number, parameters in ((2, {"paths": ["../private.py"]}), (3, params)):
            requests.append({"jsonrpc": "2.0", "id": number, "method": "tools/call", "params": {
                "name": "engineering_query", "arguments": {"operation": "diagnosis", "root": str(self.root),
                                                            "parameters": parameters}}})
        mcp = self.command("tools/kb-mcp/server.py", stdin="".join(json.dumps(row) + "\n" for row in requests))
        replies = {row["id"]: row for row in map(json.loads, mcp.stdout.splitlines())}
        failed = json.loads(replies[2]["result"]["content"][0]["text"])
        self.assertEqual(failed["status"], "unavailable")
        recovered = json.loads(replies[3]["result"]["content"][0]["text"])["payload"]
        self.assertEqual(recovered["observation_id"], view["observation_id"])
        self.assertEqual(set(recovered["sources"]), {"client.py"})
        self.assertTrue(recovered["questions"])
        self.assertEqual(sorted(p.name for p in self.base.iterdir()), ["project"])

    def test_routine_tools_no_diagnostic_scan_and_nonrepair_prompt_no_hint(self):
        for event, payload in (
            ("UserPromptSubmit", {"prompt": "今天星期几"}),
            ("PreToolUse", {"tool_name": "exec_command", "tool_input": {"cmd": "git status --short"}}),
            ("PostToolUse", {"tool_name": "exec_command", "tool_input": {"cmd": "git status --short"}}),
        ):
            result = self.command("scripts/kb/guardian_advisory.py", event,
                                  stdin=json.dumps({"session_id": "task-b", "cwd": str(self.root), **payload}))
            self.assertNotIn("主动诊断", result.stdout)
            self.assertNotIn("query diagnosis", result.stdout)
        # The pure hint path has no filesystem access even for a repair prompt.
        audit = '''import sys
sys.path.insert(0, sys.argv[1])
from execution_method import diagnostic_hint
diagnostic_hint("修复")
def check(event, args):
    if event == "open" or event in {"os.scandir", "subprocess.Popen", "os.mkdir"}:
        raise RuntimeError("hint performed project I/O")
sys.addaudithook(check)
assert "query diagnosis" in diagnostic_hint("修复超时")
assert diagnostic_hint("今天星期几") == ""
'''
        result = subprocess.run([sys.executable, "-B", "-c", audit, str(ROOT / "scripts/kb")],
            env=self.env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_actual_managed_input_contains_diagnosis_instruction(self):
        from tests.test_r3_real_entry_chain import _Chain
        chain = _Chain(self.base / "managed", mode="wellbehaved")
        done = chain.run()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        from execution_method import execution_method_prompt
        self.assertIn(execution_method_prompt(), chain.captured_prompt())
        self.assertIn("首改/变更/收尾用 diagnosis/源码查入口", chain.captured_prompt())
        self.assertIn("消费→失败恢复/取消释放", chain.captured_prompt())
        self.assertEqual(chain.probe().stdout.strip(), "ok 2")


if __name__ == "__main__":
    unittest.main()
