"""Deterministic report assembly; real local commands, no business models."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(os.environ.get("SULDE_REPORT_EVIDENCE_SOURCE_ROOT", str(Path(__file__).resolve().parents[1]))).resolve()
sys.path.insert(0, str(ROOT / "scripts/kb"))
from engineering_contract import digest
import report_evidence as evidence


class ReportEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        (self.root / ".codex-agent").mkdir()
        (self.root / "check.py").write_text("print('ok')\n", encoding="utf-8")
        self.run = "run-" + "1" * 24
        stamp = self.root.stat()
        self.binding = {"schema": "sulde-guardian-execution-binding-v1", "task_id": "example",
            "worktree": {"path": str(self.root), "device": stamp.st_dev, "inode": stamp.st_ino},
            "task_definition_sha256": "a" * 64}
        self.sha = digest(self.binding)
        self.binding_path = ".codex-agent/example.task-binding.json"
        self.ledger = ".codex-agent/example.run.jsonl"
        self.write(self.binding_path, {"schema": "sulde-guardian-execution-binding-artifact-v1",
            "binding": self.binding, "binding_sha256": self.sha})
        self.write(self.ledger, {"schema": "sulde-run-event-v1", "type": "execution.requested",
            "run_id": self.run, "execution_binding_sha256": self.sha})
        self.context = dict(binding_path=self.binding_path, binding_sha256=self.sha,
                            ledger_path=self.ledger, run_id=self.run)

    def write(self, name, data):
        (self.root / name).write_text(json.dumps(data) + "\n", encoding="utf-8")

    def execute(self, argv=None, **kw):
        return evidence.execute(self.root, inputs=["check.py"],
            argv=argv or [sys.executable, "-B", "check.py"], **self.context, **kw)

    def show(self, result, **kw):
        return evidence.project(self.root, result["receipt"], **{**self.context, **kw})

    def test_normal_real_command_and_old_report_contract(self):
        from tests.test_r3_real_entry_chain import load_runtime_module
        runtime = load_runtime_module()
        result = self.execute()
        self.assertEqual(result["status"], "ready", result)
        line = result["report_line"]
        report = runtime.report_template(runtime.report_contract_for_brief("task"))
        report = report.replace(runtime.REPORT_CONTRACT["evidence_schema"], line)
        contract = {**runtime.report_contract_for_brief("task"),
                    "execution_binding_sha256": self.sha, "enforce_current_execution_binding": True}
        self.assertTrue(runtime.task_report_verdict(report, contract)["passed"], report)
        self.assertEqual(result["count_unit"], "command-execution")
        self.assertEqual(result["input_closure"], "declared-not-proven")
        self.assertEqual(self.show(result)["report_line"], line)
        self.assertEqual(result["execution_count_increment"], 1)
        self.assertEqual(self.show(result)["execution_count_increment"], 0)

    def test_replay_never_spawns_or_writes_and_original_evidence_survives(self):
        result = self.execute()
        snapshot = {p.relative_to(self.root).as_posix(): p.read_bytes()
                    for p in self.root.rglob("*") if p.is_file()}
        with patch("verification_plan.subprocess.Popen", side_effect=AssertionError("unexpected execution")):
            for _ in range(3):
                self.assertEqual(self.show(result)["status"], "ready")
        self.assertEqual(snapshot, {p.relative_to(self.root).as_posix(): p.read_bytes()
                                   for p in self.root.rglob("*") if p.is_file()})
        second = self.execute()
        self.assertNotEqual(result["receipt"], second["receipt"])
        self.assertTrue((self.root / result["receipt"]).exists())

    def test_parser_unavailable_preserves_execution_fact_without_ready_line(self):
        result = self.execute()
        with patch("sulde.loader.load_module", side_effect=FileNotFoundError("injected")):
            observed = self.show(result)
        self.assertEqual(observed["status"], "unavailable")
        self.assertEqual(observed["execution_status"], "passed")
        self.assertEqual(observed["exit_code"], 0)
        self.assertEqual(observed["receipt"], result["receipt"])
        self.assertIsNone(observed["report_line"])
        self.assertEqual(self.show(result)["status"], "ready")

    def test_failed_command_timeout_and_missing_executable_never_render_success(self):
        for argv, timeout in (([sys.executable, "-c", "raise SystemExit(7)"], 2),
                              ([sys.executable, "-c", "import time;time.sleep(2)"], .05),
                              ([str(self.root / "missing-executable")], 2)):
            with self.subTest(argv=argv):
                result = self.execute(argv, timeout=timeout)
                self.assertNotEqual(result["status"], "ready", result)
                self.assertIsNone(result["report_line"])
                self.assertTrue((self.root / result["receipt"]).exists())

    def test_text_mention_does_not_substitute_an_execution(self):
        result = self.execute([sys.executable, "-c", "print('python -m unittest: 99 passed')"])
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["argv"][1], "-c")
        self.assertNotEqual(result["command"], "python -m unittest")
        self.assertEqual(result["semantic_verification"], "not_inferred")

    def test_successful_argv_unrepresentable_by_old_parser_is_not_ready(self):
        # Preserve successful execution facts without claiming v1 can consume them.
        argvs = (
            (
                [sys.executable, "-c", "from pathlib import Path; raise SystemExit(0 if Path('check.py').is_file() else 1)  # exit 1"],
                [sys.executable, "-c", "print('x count=2 x')"],
                [sys.executable, "-c", "print('任务未完成')"],
            )
            if os.name == "nt"
            else (
                ["sh", "-c", "test -f check.py || exit 1"],
                ["printf", "x count=2 x"],
                ["printf", "任务未完成"],
            )
        )
        for argv in argvs:
            with self.subTest(argv=argv):
                result = self.execute(argv)
                self.assertEqual(result["execution_status"], "passed")
                self.assertEqual(result["exit_code"], 0)
                self.assertEqual(result["status"], "unrepresentable")
                self.assertIsNone(result["report_line"])
                self.assertTrue(result["report_format_failures"])
                self.assertEqual(self.show(result)["execution_count_increment"], 0)

    def test_source_changes_during_or_after_check_are_not_success(self):
        result = self.execute([sys.executable, "-c",
            "from pathlib import Path;Path('check.py').write_text('changed')"])
        self.assertIsNone(result["report_line"])
        self.assertEqual(result["execution_status"], "inconclusive")
        good = self.execute([sys.executable, "-c", "print('ok')"])
        (self.root / "check.py").write_text("changed-again", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "input.*changed"):
            self.show(good)

    def test_other_run_or_binding_is_not_replayed(self):
        result = self.execute()
        for changes in ({"run_id": "run-" + "2" * 24}, {"binding_sha256": "d" * 64}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.show(result, **changes)
        row = json.loads((self.root / self.ledger).read_text(encoding="utf-8"))
        row["run_id"] = "run-" + "2" * 24
        self.write(self.ledger, row)
        with self.assertRaises(ValueError):
            self.show(result)

    def test_rehashed_other_task_plan_or_missing_observation_is_still_rejected(self):
        # Rehashing metadata is not authority to relabel an old observation.
        for variant in ("other_task", "missing_environment"):
            result = self.execute()
            manifest = json.loads((self.root / result["receipt"]).read_text(encoding="utf-8"))
            plan = json.loads((self.root / manifest["plan"]["path"]).read_text(encoding="utf-8"))
            row = json.loads((self.root / manifest["evidence"]["path"]).read_text(encoding="utf-8"))
            if variant == "other_task":
                plan["binding"]["task_id"] = "different-task"
                row["binding"] = plan["binding"]
            else:
                plan["report_context"]["environment"]["sha256"] = None
            row["plan_sha256"] = digest(plan)
            self.write(manifest["plan"]["path"], plan)
            self.write(manifest["evidence"]["path"], row)
            import hashlib
            for name in ("plan", "evidence"):
                manifest[name]["sha256"] = hashlib.sha256((self.root / manifest[name]["path"]).read_bytes()).hexdigest()
            self.write(result["receipt"], manifest)
            with self.subTest(variant=variant), self.assertRaises((TypeError, ValueError)):
                self.show(result)

    def test_missing_receipt_and_modified_log_or_plan_are_not_reconstructed(self):
        for target in ("receipt", "log", "plan"):
            with self.subTest(target=target):
                result = self.execute()
                receipt = json.loads((self.root / result["receipt"]).read_text(encoding="utf-8"))
                if target == "receipt":
                    (self.root / result["receipt"]).unlink()
                elif target == "plan":
                    (self.root / receipt["plan"]["path"]).write_text("{}", encoding="utf-8")
                else:
                    row = json.loads((self.root / receipt["evidence"]["path"]).read_text(encoding="utf-8"))
                    (self.root / row["log"]["path"]).write_text("forged", encoding="utf-8")
                with self.assertRaises((OSError, ValueError)):
                    self.show(result)

    def test_bad_binding_does_not_start_command(self):
        with patch("verification_plan.subprocess.Popen", side_effect=AssertionError("started")):
            for changes in ({"run_id": "wrong"}, {"binding_sha256": "0" * 64}):
                with self.subTest(changes=changes), self.assertRaises(ValueError):
                    evidence.execute(self.root, inputs=["check.py"], argv=["missing"],
                                     **{**self.context, **changes})
        self.assertFalse((self.root / ".codex-agent/report-evidence").exists())

    def test_symlink_and_unknown_observation_fail_without_success(self):
        result = self.execute()
        original = self.root / "check.py"
        original.rename(self.root / "moved.py")
        original.symlink_to("moved.py")
        with self.assertRaises((OSError, ValueError)):
            self.show(result)
        with self.assertRaises((OSError, ValueError)):
            self.execute()

    def test_environment_secrets_are_not_exposed(self):
        with patch.dict(os.environ, {"REPORT_EVIDENCE_TEST_SECRET": "private-value-do-not-publish"}):
            result = self.execute()
        for path in self.root.rglob("*.json"):
            self.assertNotIn("private-value-do-not-publish", path.read_text(encoding="utf-8"))
        self.assertNotIn("private-value-do-not-publish", json.dumps(result))
        self.assertEqual(result["environment_scope"], "launch-environment-not-child-toolchain")


if __name__ == "__main__":
    unittest.main()
