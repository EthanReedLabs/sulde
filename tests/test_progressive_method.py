"""A bounded default plus a current, source-bound reference, without task I/O."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(os.environ.get("SULDE_METHOD_TEST_ROOT") or Path(__file__).resolve().parents[1])
sys.path.insert(0, str(ROOT / "scripts/kb"))
import execution_method
from engineering_entry import safe_evaluate


class ProgressiveMethodTests(unittest.TestCase):
    def test_plain_describe_normal_control_is_still_read_only(self):
        view = safe_evaluate("query", "describe")
        self.assertEqual(view["payload"]["schema"], "sulde-engineering-capabilities-v1")
        self.assertFalse(view["payload"]["persisted"])
        self.assertNotIn("guide", view["payload"])

    def test_default_is_bounded_and_retains_critical_boundaries(self):
        text = execution_method.execution_method_prompt()
        self.assertLess(len(text.encode("utf-8")), 1500)
        for boundary in ("不新增权限", "最小设计", "预期失败明确", "异步/回调/重入/状态变化",
                         "失败恢复/取消释放", "不得修改被测实现", "不伪造成功", "不自行 accepted"):
            self.assertIn(boundary, text)
        self.assertEqual(text.count(execution_method.outcome_method()), 1)

    def test_reference_is_explicit_rootless_and_bound_to_actual_text(self):
        view = safe_evaluate("query", "describe", {"guide": "execution"})
        guide = view.get("payload", {}).get("guide")
        self.assertIsNotNone(guide, view)
        text = guide["text"]
        self.assertEqual(guide["sha256"], hashlib.sha256(text.encode()).hexdigest())
        self.assertIn("同一失败两次无新证据", text)
        self.assertIn("保许可证/来源/API 文档", text)
        self.assertFalse(guide["agent_behavior_verified"])
        self.assertNotIn("input_sha256", view)
        from engineering_contract import digest
        self.assertEqual(view["evaluation"]["input_sha256"],
                         digest({"guide": "execution", "producer": view["producer"]}))
        self.assertEqual({row["path"] for row in guide["sources"]},
                         {"scripts/kb/execution_method.py", "spec/task-authoring.md"})

    def test_unknown_topic_does_not_choose_another_task_or_create_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = safe_evaluate("query", "describe", {"guide": "private-topic"}, root=root)
            self.assertEqual(result.get("request_reason"), "unsupported_guide_request")
            self.assertEqual(list(root.iterdir()), [])
            self.assertNotIn("private-topic", json.dumps(result))

    def test_operation_details_are_requested_not_inferred_from_describe(self):
        default = safe_evaluate("query", "describe")["payload"]
        self.assertNotIn("operations", default["host_operations"])
        guide = safe_evaluate("query", "describe", {"guide": "operations"})["payload"]["guide"]
        self.assertEqual(guide["topic"], "operations")
        self.assertEqual(guide["operations"]["codex"]["operations"]["terminal"]["state"], "declared")
        self.assertIsNone(guide["operations"]["codex"]["observed_at"])
        self.assertEqual(guide["operations"]["adapter:cli-jsonl-v1"]["operations"]["mcp"]["state"], "unsupported")
        self.assertEqual([r["path"] for r in guide["sources"]], ["scripts/kb/host_capabilities.py"])

    def test_actual_cli_returns_full_reference_without_a_project(self):
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
        result = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/kb/engineering_entry.py"),
            "query", "describe", "--input-json", '{"guide":"execution"}'],
            env=env, capture_output=True, text=True, timeout=10, encoding="utf-8", errors="replace")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("guide", json.loads(result.stdout)["payload"])

    def test_actual_mcp_guide_needs_no_project_configuration(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            environment = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1",
                "SULDE_HOME": str(base / "sulde"), "SULDE_KB_HOME": str(base / "kb"),
                "SULDE_MCP_OBSERVE_INITIALIZE": "0"}
            environment.pop("SULDE_ENGINEERING_ROOTS", None)
            frames = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2024-11-05", "capabilities": {},
                "clientInfo": {"name": "guide-fixture", "version": "1"}}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"}]
            for number, parameters in ((2, {"guide": "execution"}), (3, {"guide": "unknown"})):
                frames.append({"jsonrpc": "2.0", "id": number, "method": "tools/call", "params": {
                    "name": "engineering_query", "arguments": {"operation": "describe",
                    "root": str(base / "unconfigured-project"), "parameters": parameters}}})
            result = subprocess.run([sys.executable, "-B", str(ROOT / "tools/kb-mcp/server.py")],
                input="".join(json.dumps(frame) + "\n" for frame in frames), env=environment,
                capture_output=True, text=True, timeout=10, encoding="utf-8", errors="replace")
            self.assertEqual(result.returncode, 0, result.stderr)
            replies = {row["id"]: row for row in map(json.loads, result.stdout.splitlines())}
            guide = json.loads(replies[2]["result"]["content"][0]["text"])
            self.assertEqual(guide["payload"]["guide"]["topic"], "execution")
            invalid = json.loads(replies[3]["result"]["content"][0]["text"])
            self.assertEqual(invalid["request_reason"], "unsupported_guide_request")
            self.assertTrue(replies[3]["result"]["isError"])
            self.assertEqual(list(base.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
