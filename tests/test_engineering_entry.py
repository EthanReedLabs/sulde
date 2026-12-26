"""Actual CLI with no packages/KB/graph and read-only audit; capability, not model tests."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/kb"))
import engineering_contract as ec
import engineering_entry as entry


class EntryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.runtime = self.root / "runtime/scripts/kb"
        self.runtime.mkdir(parents=True)
        shutil.copytree(ROOT / "sulde", self.root / "runtime/sulde", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        for name in ("engineering_contract.py", "engineering_entry.py", "execution_method.py", "requirement_evidence.py", "goal_feedback.py", "task_closeout.py", "verification_plan.py", "task_context.py", "prediction_checkpoint.py", "runtime_adapters.py", "host_capabilities.py", "execution_assistance.py", "diagnostic_chain.py", "reuse_languages.py", "task_issues.py", "platform_runtime.py", "process_lifecycle.py", "execution_backend.py", "pipe_readiness.py"):
            shutil.copyfile(ROOT / "scripts/kb" / name, self.runtime / name)
        (self.root / "runtime/spec").mkdir()
        for name in ("requirement-evidence.md", "task-closeout.md", "verification-plan.md", "task-context.md", "prediction-checkpoint.md", "execution-assistance.md", "task-authoring.md"):
            shutil.copyfile(ROOT / "spec" / name, self.root / "runtime/spec" / name)
        self.environment = {**os.environ, "HOME": str(self.root / "absent-home"),
                            "SULDE_HOME": str(self.root / "absent-sulde"),
                            "SULDE_KB_HOME": str(self.root / "absent-kb")}
        self.environment.pop("PYTHONPATH", None)
        self.environment.pop("PYTHONDONTWRITEBYTECODE", None)

    def snapshot(self):
        return {p.relative_to(self.root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in self.root.rglob("*") if p.is_file()}

    def run_cli(self, *args):
        # -S excludes site-packages (including yaml); no -B tests the entry's own setting.
        return subprocess.run([sys.executable, "-S", str(self.runtime / "engineering_entry.py"), *args],
                              cwd=self.root, env=self.environment, capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=5)

    def test_normal_no_dependencies_no_active_writes_and_exact_identity(self):
        before = self.snapshot()
        result = self.run_cli("query", "describe")
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        value = json.loads(result.stdout)
        self.assertEqual(value["schema"], ec.VIEW_SCHEMA)
        self.assertEqual(value["binding"], {"kind": "ephemeral"})
        self.assertEqual(value["payload"]["operations"]["query"]["describe"], "available")
        self.assertTrue(value["payload"]["mcp_wired"])
        self.assertFalse(value["payload"]["agent_behavior_verified"])
        operations = value["payload"]["host_operations"]
        self.assertEqual(operations["parameters"], {"guide": "operations"})
        self.assertFalse(operations["current_host_verified"])
        for source in value["sources"]:
            path = self.root / "runtime" / source["path"]
            self.assertEqual(source["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(value["producer"]["code_sha256"], ec.digest(value["sources"]))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["runtime"])
        self.assertNotIn(str(self.root), result.stdout)

    def test_every_unimplemented_operation_returns_unsupported_without_state(self):
        before = self.snapshot()
        for action, ops in (("query", ec.QUERY_OPERATIONS[1:]), ("record", ec.RECORD_OPERATIONS)):
            for operation in ops:
                if operation in (entry.AVAILABLE_QUERY if action == "query" else entry.AVAILABLE_RECORD):
                    continue
                with self.subTest(action=action, operation=operation):
                    result = self.run_cli(action, operation)
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertEqual(json.loads(result.stdout)["status"], "unsupported")
        self.assertEqual(before, self.snapshot())
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["runtime"])

    def test_unknown_operation_is_not_silent_success(self):
        result = self.run_cli("query", "invented")
        self.assertEqual(result.returncode, 2)
        self.assertIn("invalid choice", result.stderr)

    def test_missing_distributed_spec_is_unavailable_not_capability_success(self):
        (self.root / "runtime/spec/requirement-evidence.md").unlink()
        result = self.run_cli("query", "describe")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stdout)["status"], "unavailable")

    def test_identity_read_over_budget_is_unavailable(self):
        target = self.runtime / "engineering_contract.py"
        with target.open("a") as stream:
            stream.write("\n#" + "x" * (8 * 1024 * 1024))
        result = self.run_cli("query", "describe")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["status"], "unavailable")
        self.assertFalse(list(self.root.rglob("*.pyc")))

    def test_readonly_query_audit_rejects_even_transient_write_attempts(self):
        # Runs actual entry with a CPython audit hook. No final-state-only claim.
        script = '''import os, runpy, sys
sys.dont_write_bytecode = True
def audit(event, args):
    if event == "open":
        mode, flags = args[1], args[2]
        if (isinstance(mode, str) and any(c in mode for c in "wax+")) or (isinstance(flags, int) and flags & (os.O_WRONLY|os.O_RDWR|os.O_CREAT|os.O_TRUNC|os.O_APPEND)):
            raise RuntimeError("unexpected query write")
    if event in {"os.mkdir", "os.remove", "os.rename", "os.rmdir", "subprocess.Popen"}:
        raise RuntimeError("unexpected query side effect")
sys.addaudithook(audit)
sys.path.insert(0, sys.argv[1])
sys.argv = [sys.argv[1] + "/engineering_entry.py", "query", "describe"]
runpy.run_path(sys.argv[0], run_name="__main__")
'''
        result = subprocess.run([sys.executable, "-S", "-B", "-c", script, str(self.runtime)],
                                env=self.environment, capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["payload"]["phase"], "evidence-closeout")

    def test_describe_latency_twenty_five_successful_samples(self):
        pure, cold = [], []
        producer, sources = entry._identity(ec.EvaluationBudget(deadline=time.monotonic() + 1))
        for _ in range(25):
            start = time.perf_counter()
            entry.describe(producer=producer, sources=sources)
            pure.append((time.perf_counter() - start) * 1000)
            start = time.perf_counter()
            result = self.run_cli("query", "describe")
            cold.append((time.perf_counter() - start) * 1000)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        pure_p95, cold_p95 = sorted(pure)[23], sorted(cold)[23]
        print(json.dumps({"engineering_latency_ms": {"samples": 25, "pure_p95": pure_p95,
                         "cold_p95": cold_p95, "cold_median": statistics.median(cold)}}))
        self.assertLess(pure_p95, 10)
        self.assertLess(cold_p95, 500)
