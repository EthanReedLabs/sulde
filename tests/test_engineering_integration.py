"""Fresh CLI/MCP capability and artifact consumers, independent of installed KB."""
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(os.environ.get("SULDE_ENGINEERING_SOURCE_ROOT", str(Path(__file__).resolve().parents[1]))).resolve()


class IntegrationTests(unittest.TestCase):
    def test_git_context_and_checkpoint_through_cli_and_mcp(self):
        sys.path.insert(0, str(ROOT / "scripts/kb"))
        from engineering_contract import task_binding
        from requirement_evidence import workspace_key
        with tempfile.TemporaryDirectory() as name:
            base = Path(name).resolve()
            root = base / "project"
            root.mkdir()
            source = root / "app.py"
            source.write_text("VALUE=1\n", encoding="utf-8")
            for args in (["init", "-q"], ["add", "."],
                    ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.com", "commit", "-qm", "base"]):
                subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
            oid = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"],
                text=True, encoding="utf-8", errors="replace").strip()
            marker = base / "hook-executed"
            hook = base / "fsmonitor"
            hook.write_text("#!" + sys.executable + "\nimport os\n"
                + "with open(" + repr(str(marker)) + ", 'a') as f: f.write('executed\\n')\n"
                + "os.write(1, b'1\\0')\n", encoding="utf-8")
            hook.chmod(0o700)
            subprocess.run(["git", "-C", str(root), "config", "core.fsmonitor", str(hook)], check=True)
            config = (root / ".git/config").read_bytes()
            binding = task_binding(project_key="integration", workspace_key=workspace_key(root), task_id="task",
                task_version="1", definition_sha256="a" * 64, caller_instance="caller", adapter="test")
            env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": "",
                "SULDE_HOME": str(base / "home"), "SULDE_KB_HOME": str(base / "kb"),
                "SULDE_ENGINEERING_ROOTS": json.dumps([str(root)]), "SULDE_MCP_OBSERVE_INITIALIZE": "0"}

            def cli(action, operation, params):
                done = subprocess.run([sys.executable, "-S", "-B", str(ROOT / "scripts/kb/engineering_entry.py"),
                    action, operation, "--root", str(root), "--input-json", json.dumps(params)],
                    env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                return json.loads(done.stdout)["payload"]

            opened = cli("record", "prediction", {"binding": binding, "request_id": "open", "expected_revision": 0,
                "data": {"action": "open", "definition": {"baseline": oid, "timing": "before_change", "expectations": [
                    {"path": "app.py", "role": "required_change", "due_node": "after_logical_change_complete"}]}}})
            self.assertTrue(opened["persisted"])
            source.write_text("VALUE=2\n", encoding="utf-8")
            queries = {"context": {"paths": ["app.py"], "baseline": oid}, "checkpoint": {
                "binding": binding, "prediction_version": 1, "trigger": "after_logical_change_complete"}}
            views = {operation: cli("query", operation, params) for operation, params in queries.items()}
            self.assertEqual(views["context"]["diff"]["changed_paths"], ["app.py"])
            self.assertEqual(views["checkpoint"]["suggestion"], "as_predicted")
            requests = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"}]
            for index, (operation, params) in enumerate(queries.items(), 2):
                requests.append({"jsonrpc": "2.0", "id": index, "method": "tools/call", "params": {
                    "name": "engineering_query", "arguments": {"operation": operation, "root": str(root), "parameters": params}}})
            done = subprocess.run([sys.executable, "-S", "-B", str(ROOT / "tools/kb-mcp/server.py")],
                input="".join(json.dumps(row) + "\n" for row in requests), env=env, capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=10)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            replies = [json.loads(line) for line in done.stdout.splitlines()]
            for response, operation in zip(replies[1:], queries):
                payload = json.loads(response["result"]["content"][0]["text"])["payload"]
                identity = "sourceVersion" if operation == "context" else "facts_sha256"
                self.assertEqual(payload[identity], views[operation][identity])
            self.assertEqual(len(replies), 3)
            self.assertFalse(marker.exists())
            self.assertEqual((root / ".git/config").read_bytes(), config)

    def test_actual_mcp_context_without_graph_or_kb(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            (root / "app.py").write_text("def example():\n    return 7\n", encoding="utf-8")
            requests = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "engineering_query", "arguments": {"operation": "context", "root": str(root), "parameters": {"paths": ["app.py"]}}}},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "engineering_query", "arguments": {"operation": "assistance", "root": str(root)}}},
            ]
            env = {**os.environ, "SULDE_HOME": str(root / "absent-home"), "SULDE_KB_HOME": str(root / "absent-kb"),
                   "SULDE_ENGINEERING_ROOTS": json.dumps([str(root)]), "SULDE_MCP_OBSERVE_INITIALIZE": "0", "PYTHONPATH": ""}
            done = subprocess.run([sys.executable, "-S", "-B", str(ROOT / "tools/kb-mcp/server.py")],
                input="".join(json.dumps(r) + "\n" for r in requests), env=env, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=10)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            rows = [json.loads(line) for line in done.stdout.splitlines()]
            self.assertEqual(rows[0]["result"]["protocolVersion"], "2024-11-05")
            view = json.loads(rows[1]["result"]["content"][0]["text"])
            self.assertEqual(view["payload"]["entries"]["app.py"]["definitions"][0]["name"], "example")
            self.assertEqual(json.loads(rows[2]["result"]["content"][0]["text"])["payload"]["status"], "basic")
            self.assertEqual(sorted(p.name for p in root.iterdir()), ["app.py"])

    def test_local_context_startup_budget_twenty_samples_not_end_to_end_claim(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            (root / "app.py").write_text("def example():\n    return 7\n", encoding="utf-8")
            samples = []
            for _ in range(20):
                start = time.perf_counter()
                done = subprocess.run([sys.executable, "-S", "-B", str(ROOT / "scripts/kb/engineering_entry.py"),
                    "query", "context", "--root", str(root), "--input-json", '{"paths":["app.py"]}'],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5)
                samples.append((time.perf_counter() - start) * 1000)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertEqual(json.loads(done.stdout)["payload"]["status"], "located")
            print(json.dumps({"phase3_context_startup_ms": {"samples": samples, "median": statistics.median(samples), "p95": sorted(samples)[18]}}))
            self.assertLess(sorted(samples)[18], 500)
