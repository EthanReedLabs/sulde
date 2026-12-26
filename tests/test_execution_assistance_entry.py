"""Actual CLI/MCP and runner stdin boundaries. The provider is a local script."""
import hashlib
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
sys.path.insert(0, str(ROOT / "scripts/kb"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import execution_assistance as assistance
from engineering_contract import EvaluationBudget, task_binding
from requirement_evidence import workspace_key
from test_runtime_adapters import AdapterChain, PROVIDER


def binding(root, task="task"):
    return task_binding(project_key="assistance-test", workspace_key=workspace_key(root), task_id=task,
                        task_version="1", definition_sha256="a" * 64, caller_instance="caller", adapter=PROVIDER)


class AssistanceEntryTests(unittest.TestCase):
    def cli(self, root, params):
        return subprocess.run([sys.executable, "-S", "-B", str(ROOT / "scripts/kb/engineering_entry.py"),
            "query", "assistance", "--root", str(root), "--input-json", json.dumps(params)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})

    def test_actual_cli_mcp_same_plan_no_kb_or_graph(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            params = {"binding": binding(root), "diagnostic": "environment"}
            cli = self.cli(root, params)
            self.assertEqual(cli.returncode, 0, cli.stdout + cli.stderr)
            wanted = json.loads(cli.stdout)["payload"]
            requests = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "engineering_query",
                    "arguments": {"operation": "assistance", "root": str(root), "parameters": params}}}]
            env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": "",
                   "SULDE_HOME": str(root / "absent-home"), "SULDE_KB_HOME": str(root / "absent-kb"),
                   "SULDE_ENGINEERING_ROOTS": json.dumps([str(root)]), "SULDE_MCP_OBSERVE_INITIALIZE": "0"}
            done = subprocess.run([sys.executable, "-S", "-B", str(ROOT / "tools/kb-mcp/server.py")],
                input="".join(json.dumps(r) + "\n" for r in requests), capture_output=True, text=True,
                encoding="utf-8", errors="replace", env=env, timeout=10)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            response = json.loads(done.stdout.splitlines()[1])
            self.assertEqual(json.loads(response["result"]["content"][0]["text"])["payload"], wanted)
            self.assertEqual(list(root.iterdir()), [])

    def test_audit_proves_query_never_attempts_write(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            script = '''import os,runpy,sys
sys.dont_write_bytecode=True
def audit(event,args):
    if event=='open' and isinstance(args[2],int) and args[2] & (os.O_WRONLY|os.O_RDWR|os.O_CREAT|os.O_TRUNC|os.O_APPEND):
        raise RuntimeError('query write')
    if event in {'os.mkdir','os.remove','os.rename','subprocess.Popen'}: raise RuntimeError('query mutation')
sys.addaudithook(audit)
sys.path.insert(0,sys.argv[1])
sys.argv=[sys.argv[1]+'/engineering_entry.py','query','assistance','--root',sys.argv[2],'--input-json',sys.argv[3]]
runpy.run_path(sys.argv[0],run_name='__main__')
'''
            done = subprocess.run([sys.executable, "-S", "-B", "-c", script, str(ROOT / "scripts/kb"), str(root),
                json.dumps({"binding": binding(root)})], capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=5)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertEqual(json.loads(done.stdout)["payload"]["proposal"]["mode"], "basic")

    def test_real_runner_input_and_delivery_receipt_with_omission_control(self):
        for enabled in (False, True):
            with self.subTest(enabled=enabled), tempfile.TemporaryDirectory() as name:
                chain = AdapterChain(Path(name).resolve())
                params = {"binding": binding(chain.root, "embed"), "assistance": enabled, "diagnostic": "environment"}
                path = chain.chain.state / "engineering.json"
                path.write_text(json.dumps(params), encoding="utf-8")
                done = chain.run(extra=("--engineering-mapping", ".codex-agent/engineering.json"))
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                prompt = (chain.chain.state / "prompt.txt").read_text(encoding="utf-8")
                history = assistance.rows(chain.root, params["binding"], EvaluationBudget(time.monotonic() + 2))
                self.assertEqual("可选定点辅助" in prompt, enabled)
                self.assertEqual(len(history), int(enabled))
                self.assertEqual(chain.chain.probe().returncode, 0)
                if enabled:
                    row = history[0]["payload"]
                    self.assertEqual(row["delivery"], "observed_stdin")
                    text = prompt[prompt.index("\n可选定点辅助"):]
                    self.assertEqual(row["content_sha256"], hashlib.sha256(text.encode()).hexdigest())
                    self.assertEqual(row["behavior"], "not_inferred")
                    self.assertLessEqual(len(text), 800)
                    self.assertEqual(row["plan"]["context"]["observed_model"], "unknown")

    def test_actual_closed_stdin_records_unconfirmed_not_delivered(self):
        with tempfile.TemporaryDirectory() as name:
            chain = AdapterChain(Path(name).resolve())
            params = {"binding": binding(chain.root, "embed"), "assistance": True, "diagnostic": "environment"}
            (chain.chain.state / "engineering.json").write_text(json.dumps(params), encoding="utf-8")
            source = chain.script.read_text(encoding="utf-8")
            chain.script.write_text(source.replace("prompt=sys.stdin.read()", "os.close(0)\nprompt='not-read'"), encoding="utf-8")
            chain.chain.brief.chmod(0o600)
            with chain.chain.brief.open("a", encoding="utf-8") as stream:
                stream.write("\n" + "bounded pipe test " * 20000)
            chain.chain.brief.chmod(0o400)
            done = chain.run(extra=("--engineering-mapping", ".codex-agent/engineering.json"))
            history = assistance.rows(chain.root, params["binding"], EvaluationBudget(time.monotonic() + 2))
            self.assertEqual(len(history), 1, done.stdout + done.stderr)
            self.assertEqual(history[0]["payload"]["delivery"], "send_unconfirmed")
            self.assertEqual(assistance._state(history)["count"], 0)

    def test_wrong_mapping_degrades_without_changing_business_result(self):
        with tempfile.TemporaryDirectory() as name:
            chain = AdapterChain(Path(name).resolve())
            params = {"binding": binding(chain.root, "different-task"), "assistance": True}
            (chain.chain.state / "engineering.json").write_text(json.dumps(params), encoding="utf-8")
            done = chain.run(extra=("--engineering-mapping", ".codex-agent/engineering.json"))
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertIn("engineering assistance unavailable", done.stderr)
            self.assertFalse((chain.root / ".ai-workspace/engineering/assistance-v1").exists())

    def test_twenty_paired_pure_and_cold_queries_with_budgets(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            pure, basic, targeted = [], [], []
            for index in range(20):
                start = time.perf_counter()
                assistance.select([{"reason": "engineering_gap"}])
                pure.append((time.perf_counter() - start) * 1000)
                conditions = [False, True] if index % 2 else [True, False]
                for extra in conditions:
                    start = time.perf_counter()
                    done = self.cli(root, {"binding": binding(root), **({"diagnostic": "environment"} if extra else {})})
                    (targeted if extra else basic).append((time.perf_counter() - start) * 1000)
                    self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            result = {"pairs": 20, "pure_p95_ms": sorted(pure)[18], "basic_p95_ms": sorted(basic)[18],
                      "targeted_p95_ms": sorted(targeted)[18],
                      "paired_delta_median_ms": statistics.median(b - a for a, b in zip(basic, targeted)),
                      "scope": "deterministic_query_not_model_or_normal_run_latency", "model_calls": 0}
            print(json.dumps({"assistance_performance": result}))
            self.assertLess(result["pure_p95_ms"], 10)
            self.assertLess(max(result["basic_p95_ms"], result["targeted_p95_ms"]), 500)


if __name__ == "__main__":
    unittest.main()
