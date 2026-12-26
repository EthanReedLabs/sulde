"""Selection and cache invalidation through the existing public consumers."""
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SOURCE = Path(os.environ.get("D07_SOURCE_ROOT", str(ROOT)))


def load_module():
    spec = importlib.util.spec_from_file_location(
        "selection_subject", SOURCE / "scripts/kb/test-evidence.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class SelectionTests(unittest.TestCase):
    def selected(self, paths, requested="auto"):
        module = load_module()

        def git(*args, **kwargs):
            if args[0] == "diff":
                return "\0".join(paths) + "\0"
            if args[0] == "status":
                return ""
            if args[0] == "rev-parse":
                return "a" * 40
            raise AssertionError(args)

        with mock.patch.object(module, "_git", side_effect=git), mock.patch.dict(
                os.environ, {"SULDE_KB_HOME": ""}):
            return module.plan("base", requested=requested)

    def test_known_leaf_normal_control(self):
        plan = self.selected(["scripts/kb/event_query.py"])
        self.assertEqual(plan["risk"], "small")
        self.assertEqual(plan["suite"], "targeted")
        self.assertIn("tests.test_event_query_entry", plan["tests"])

    def test_test_and_document_directories_do_not_invent_a_refactor(self):
        paths = ["scripts/kb/event_query.py", "tests/test_event_query_entry.py",
                 "docs/selection/report.md", "spec/selection-notes.md"]
        plan = self.selected(paths)
        self.assertEqual(plan["risk"], "medium")
        self.assertEqual(plan["suite"], "targeted")
        self.assertEqual(plan["changed_paths"], sorted(paths))
        self.assertIn("tests.test_event_query_recovery", plan["tests"])

    def test_many_document_changes_do_not_select_the_executable_full_suite(self):
        plan = self.selected([f"docs/selection/{i}.md" for i in range(20)])
        self.assertNotEqual(plan["risk"], "refactor")
        self.assertEqual(plan["suite"], "targeted")
        self.assertIn("tests.test_stage_release_inventory", plan["tests"])

    def test_historical_goal_guidance_shape_keeps_actual_consumers(self):
        paths = ["scripts/kb/execution_method.py", "scripts/kb/goal_feedback.py",
                 "skills/dispatch-task/SKILL.md", "skills/intent-guardian/SKILL.md",
                 "spec/task-authoring.md", "spec/requirement-evidence.md",
                 "tests/test_goal_method_alignment.py", "tests/test_outcome_execution_method.py",
                 "docs/selection/report.md"]
        plan = self.selected(paths)
        self.assertEqual(plan["risk"], "medium")
        self.assertEqual(plan["suite"], "targeted")
        for consumer in ("tests.test_goal_method_alignment", "tests.test_goal_feedback",
                         "tests.test_diagnostic_prompt", "tests.test_guardian_s2_runtime",
                         "tests.test_execution_input_boundaries", "tests.test_engineering_phase2",
                         "tests.test_stage_plugin"):
            self.assertIn(consumer, plan["tests"])
        self.assertTrue(plan["impact_graph"]["scripts/kb/execution_method.py"])
        for target in plan["tests"]:
            self.assertTrue((ROOT / (target.replace(".", "/") + ".py")).is_file(), target)

    def test_unknown_code_boundaries_and_explicit_refactor_remain_full(self):
        for path in ("scripts/kb/unmapped-selection-worker.py", "hooks/pre_tool_use.py",
                     "scripts/release/install_codex_plugin.py", "scripts/kb/intent_guardian_parts/policy.py"):
            with self.subTest(path=path):
                plan = self.selected([path], requested="small")
                self.assertEqual(plan["risk"], "refactor")
                self.assertEqual(plan["suite"], "full")
                self.assertEqual(plan["tests"], [])
        self.assertEqual(self.selected(["scripts/kb/event_query.py"], "refactor")["suite"], "full")

    def test_broad_executable_changes_are_not_downgraded_by_document_filter(self):
        plan = self.selected([f"scripts/new_{i}.py" for i in range(20)])
        self.assertEqual(plan["risk"], "refactor")
        self.assertEqual(plan["suite"], "full")

    def test_companion_graph_checks_are_in_the_combined_plan(self):
        self.assertIn("tests.test_stage_release_inventory", self.selected([])["tests"])
        normal = self.selected(["docs/selection/report.md"])
        self.assertIn("tests.test_stage_release_inventory", normal["tests"])
        mixed = self.selected(["scripts/kb/event_query.py", "docs/selection/report.md"])
        self.assertEqual(mixed["suite"], "targeted")
        graph_targets = {test for targets in mixed["impact_graph"].values() for test in targets}
        self.assertTrue(graph_targets.issubset(mixed["tests"]))

    def test_explicit_maps_preserve_known_instruction_and_checkpoint_consumers(self):
        expected = {
            "skills/dispatch-task/SKILL.md": ("tests.test_model_dispatch_contract",),
            "spec/task-authoring.md": ("tests.test_model_dispatch_contract", "tests.test_task_authoring_contract"),
            "skills/intent-guardian/SKILL.md": ("tests.test_agent_owned_human_decisions",),
            "spec/requirement-evidence.md": ("tests.test_stage_release_inventory", "tests.test_stage_plugin"),
            "scripts/kb/prediction_checkpoint.py": (
                "tests.test_runtime_adapters", "tests.test_execution_assistance",
                "tests.test_task_context", "tests.test_engineering_assembly", "tests.test_engineering_entry"),
        }
        for path, consumers in expected.items():
            with self.subTest(path=path):
                plan = self.selected([path])
                self.assertEqual(plan["suite"], "targeted")
                for consumer in consumers:
                    self.assertIn(consumer, plan["tests"])
                    self.assertTrue((ROOT / (consumer.replace(".", "/") + ".py")).is_file())


class SpecIdentityTests(unittest.TestCase):
    def test_docs_and_spec_invalidate_an_actually_reusable_record_without_profile(self):
        module = load_module()
        with ExitStack() as stack:
            root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            for folder in ("scripts", "spec", "docs", "cache"):
                (root / folder).mkdir()
            runner = root / "scripts/runner.py"
            runner.write_text("pass\n", encoding="utf-8")
            contract = root / "spec/task.md"
            contract.write_text("old contract\n", encoding="utf-8")
            document = root / "docs/result.md"
            document.write_text("old report\n", encoding="utf-8")
            inventory = "scripts/runner.py\0spec/task.md\0docs/result.md\0"
            stack.enter_context(mock.patch.object(module, "ROOT", root))
            stack.enter_context(mock.patch.object(module, "RUNNER", runner))
            stack.enter_context(mock.patch.object(module, "_git", return_value=inventory))
            # This fixture closes only source/spec identity. Unavailable host
            # dependency manifests must not manufacture a reusable control.
            stack.enter_context(mock.patch.object(module, "_dependency_contents", return_value={"status": "complete", "sha256": "closed-fixture"}))
            selected = {"risk": "small", "tests": ["tests.fixture"]}
            identity = module.input_identity(selected)
            key = module._digest(identity)
            now = datetime.now(timezone.utc)
            log = root / "cache/fixture.log"
            log.write_bytes(b"controlled complete result")
            row = {"schema": module.SCHEMA, "run_id": "fixture", "evidence_key": key,
                   **{name: identity[name] for name in ("workspace_sha256", "risk", "tests", "runner_sha256")},
                   "input_identity_before": identity, "input_identity_after": identity,
                   "status": "passed", "partial": False, "exit_code": 0,
                   "result": {"complete": True, "verdict": "passed", "exit_code": 0},
                   "started_at": (now - timedelta(seconds=2)).isoformat(),
                   "ended_at": (now - timedelta(seconds=1)).isoformat(),
                   "expires_at": (now + timedelta(days=1)).isoformat(),
                   "log": log.name, "log_sha256": module.hashlib.sha256(log.read_bytes()).hexdigest()}
            (log.parent / "fixture.json").write_text(json.dumps(row), encoding="utf-8")
            self.assertIsNotNone(module.reusable_record(log.parent, module.evidence_key(selected), current=now))
            document.write_text("new report\n", encoding="utf-8")
            self.assertIsNone(module.reusable_record(log.parent, module.evidence_key(selected), current=now))
            document.write_text("old report\n", encoding="utf-8")
            self.assertIsNotNone(module.reusable_record(log.parent, module.evidence_key(selected), current=now))
            contract.write_text("new contract\n", encoding="utf-8")
            self.assertIsNone(module.reusable_record(log.parent, module.evidence_key(selected), current=now))


class SelectionEntryTests(unittest.TestCase):
    def test_actual_cli_preserves_scope_and_does_not_execute_a_plan(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            for folder in ("scripts/kb", "tests", "docs", "spec"):
                (root / folder).mkdir(parents=True)
            script = root / "scripts/kb/test-evidence.py"
            shutil.copyfile(SOURCE / "scripts/kb/test-evidence.py", script)
            marker = root / "executed"
            (root / "scripts/kb/run-isolated-tests.py").write_text(
                "from pathlib import Path\n" + f"Path({str(marker)!r}).write_text('ran')\n",
                encoding="utf-8")
            paths = ["scripts/kb/event_query.py", "tests/test_event_query_entry.py",
                     "docs/report.md", "spec/selection-notes.md"]
            for path in paths:
                (root / path).write_text("# old\n", encoding="utf-8")

            def git(*args):
                result = subprocess.run(["git", "-c", "user.name=Selection Fixture",
                    "-c", "user.email=fixture@example.com", *args], cwd=root,
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)

            git("init", "-q")
            git("add", ".")
            git("commit", "-qm", "normal control")
            for path in paths:
                (root / path).write_text("# changed\n", encoding="utf-8")
            git("add", ".")
            git("commit", "-qm", "localized change with companion files")
            environment = {**os.environ, "SULDE_KB_HOME": str(root / "empty-kb"),
                           "SULDE_TEST_EVIDENCE_HOME": str(root / "evidence"),
                           "PYTHONDONTWRITEBYTECODE": "1"}

            def plan(*extra):
                result = subprocess.run([sys.executable, "-B", str(script), "plan",
                    "--base", "HEAD~1", *extra], cwd=root, env=environment,
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                return json.loads(result.stdout)

            selected = plan()
            self.assertEqual(selected["risk"], "medium")
            self.assertEqual(selected["suite"], "targeted")
            self.assertEqual(selected["changed_paths"], sorted(paths))
            self.assertIn("tests.test_event_query_recovery", selected["tests"])
            self.assertEqual(plan("--risk", "refactor")["suite"], "full")
            (root / "scripts/kb/unmapped-worker.py").write_text("pass\n", encoding="utf-8")
            self.assertEqual(plan()["suite"], "full")
            self.assertFalse(marker.exists(), "planning must never execute the selected suite")
            self.assertFalse((root / "evidence").exists(), "planning is not a successful run receipt")


if __name__ == "__main__":
    unittest.main()
