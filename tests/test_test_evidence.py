from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "kb" / "test-evidence.py"


def load_module():
    spec = importlib.util.spec_from_file_location("sulde_test_evidence_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestEvidenceTests(unittest.TestCase):
    def test_content_binding_ignores_logs_but_invalidates_inputs_and_test_set(self) -> None:
        module = load_module()
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            (root / "scripts").mkdir()
            source = root / "scripts/runner.py"
            source.write_text("pass\n", encoding="utf-8")
            dependency = root / "requirements.txt"
            dependency.write_text("dependency==1\n", encoding="utf-8")
            log = root / "unrelated.log"
            inventory = "scripts/runner.py\0requirements.txt\0unrelated.log\0"
            selected = {"head": "old", "risk": "refactor", "tests": []}
            with mock.patch.object(module, "ROOT", root), mock.patch.object(module, "RUNNER", source), mock.patch.object(module, "_git", return_value=inventory):
                initial = module.evidence_key(selected)
                log.write_text("new diagnostic output", encoding="utf-8")
                self.assertEqual(initial, module.evidence_key({**selected, "head": "log-only-commit"}))
                dependency.write_text("dependency==2\n", encoding="utf-8")
                self.assertNotEqual(initial, module.evidence_key(selected))
                dependency.write_text("dependency==1\n", encoding="utf-8")
                self.assertNotEqual(initial, module.evidence_key({**selected, "tests": ["tests.changed"]}))
                source.write_text("raise RuntimeError()\n", encoding="utf-8")
                self.assertNotEqual(initial, module.evidence_key(selected))

    def test_source_bytecode_cleanup_removes_only_derived_files(self) -> None:
        module = load_module()
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            cache = root / "scripts" / "pkg" / "__pycache__"
            cache.mkdir(parents=True)
            (cache / "module.pyc").write_bytes(b"derived")
            source = root / "scripts" / "pkg" / "module.py"
            source.write_text("value = 1\n", encoding="utf-8")

            result = module.clean_source_bytecode(root)

            self.assertEqual(result["files_removed"], 1)
            self.assertEqual(result["directories_removed"], 1)
            self.assertTrue(source.is_file())
            self.assertFalse(cache.exists())

    def test_risk_tiers_select_targeted_or_full_scope(self) -> None:
        module = load_module()
        self.assertEqual(module.classify(["docs/note.md"]), "small")
        self.assertEqual(
            module.classify([f"docs/file-{index}.md" for index in range(5)]),
            "medium",
        )
        self.assertEqual(
            module.classify(["scripts/kb/guardian_advisory.py"]),
            "refactor",
        )
        self.assertEqual(
            module.impacted_tests(["scripts/kb/legacy_ledger_inspect.py"], "medium"),
            ["tests.test_legacy_ledger_inspect"],
        )
        self.assertEqual(
            module.impacted_tests(["scripts/kb/legacy_ledger_inspect.py"], "refactor"),
            [],
        )
        self.assertEqual(
            module.impacted_tests(["scripts/kb/agent-runtime.py"], "small"),
            ["tests.test_agent_runtime"],
        )

    def test_event_dependencies_include_summary_and_status_consumers(self) -> None:
        module = load_module()
        for source in ("event_contract.py", "event_projection_cache.py", "event_observer.py"):
            with self.subTest(source=source):
                selected = module.impacted_tests([f"scripts/kb/{source}"], "medium")
                for test in ("tests.test_event_observer", "tests.test_event_summary", "tests.test_status_read_only"):
                    self.assertIn(test, selected)
                    self.assertTrue((ROOT / f"{test.replace('.', '/')}.py").is_file())

    def test_query_dependencies_include_actual_entry_and_recovery(self) -> None:
        module = load_module()
        for source in ("scripts/kb/event_query.py", "scripts/kb/event_summary.py",
                       "scripts/kb/observation_privacy.py", "tools/kb-mcp/server.py"):
            selected = module.impacted_tests([source], "medium")
            for test in ("tests.test_event_query_bounds", "tests.test_event_query_recovery",
                         "tests.test_event_query_entry"):
                self.assertIn(test, selected, source)
                self.assertTrue((ROOT / f"{test.replace('.', '/')}.py").is_file())

    def test_codex_hook_impact_map_names_only_existing_test_modules(self) -> None:
        module = load_module()
        selected = module.impacted_tests(
            ["integrations/codex/plugins/sulde/scripts/user-prompt-submit.py"],
            "small",
        )

        self.assertIn("tests.test_codex_hook_bridge", selected)
        self.assertIn("tests.test_codex_user_prompt_adapter", selected)
        for name in selected:
            self.assertTrue(
                (ROOT / f"{name.replace('.', '/')}.py").is_file(),
                f"planned test module does not exist: {name}",
            )

    def test_reuse_requires_exact_unexpired_passing_key(self) -> None:
        module = load_module()
        now = datetime(2026, 9, 3, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            keys = {}
            for label, key, status, age in (
                ("exact", "a" * 64, "passed", 1),
                ("failed", "b" * 64, "failed", 1),
                ("stale", "c" * 64, "passed", 60),
            ):
                identity = {"workspace_sha256": key, "risk": "small", "tests": [], "runner_sha256": "d" * 64}
                keys[label] = module._digest(identity)
                ended = now - timedelta(days=age)
                log = root / (label + ".log")
                log.write_bytes(b"fixture result")
                row = {
                    "schema": module.SCHEMA,
                    "run_id": label,
                    "evidence_key": keys[label],
                    **identity,
                    "input_identity_before": identity,
                    "input_identity_after": identity,
                    "status": status,
                    "partial": False,
                    "exit_code": 0 if status == "passed" else 1,
                    "result": {"complete": True, "verdict": status, "exit_code": 0 if status == "passed" else 1},
                    "started_at": (ended - timedelta(seconds=1)).isoformat(),
                    "ended_at": ended.isoformat(),
                    "expires_at": (ended + timedelta(days=30)).isoformat(),
                    "log": log.name,
                    "log_sha256": module.hashlib.sha256(log.read_bytes()).hexdigest(),
                }
                (root / f"{label}.json").write_text(json.dumps(row), encoding="utf-8")
            self.assertEqual(
                module.reusable_record(root, keys["exact"], current=now)["run_id"],
                "exact",
            )
            self.assertIsNone(module.reusable_record(root, keys["failed"], current=now))
            self.assertIsNone(module.reusable_record(root, keys["stale"], current=now))
            (root / "v3.json").write_text(json.dumps({
                "schema": "sulde-test-evidence-v3", "plan_sha256": "e" * 64, "status": "pending"
            }), encoding="utf-8")
            self.assertIsNone(module.reusable_record(root, keys["exact"], current=now))

    def test_gc_preserves_first_failure_and_latest_full_baseline(self) -> None:
        module = load_module()
        now = datetime(2026, 9, 3, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)

            def add(label: str, *, status: str, suite: str, age: int, key: str) -> None:
                log = root / f"{label}.log"
                log.write_text(label, encoding="utf-8")
                row = {
                    "schema": module.SCHEMA,
                    "run_id": label,
                    "evidence_key": key,
                    "status": status,
                    "suite": suite,
                    "ended_at": (now - timedelta(days=age)).isoformat(),
                    "log": log.name,
                }
                (root / f"{label}.json").write_text(json.dumps(row), encoding="utf-8")

            add("first-failure", status="failed", suite="targeted", age=90, key="k")
            add("later-failure", status="failed", suite="targeted", age=80, key="k")
            add("latest-full", status="passed", suite="full", age=60, key="full")
            add("expired-pass", status="passed", suite="targeted", age=60, key="old")

            result = module.gc_records(root, current=now, ttl_days=30, max_records=2)
            self.assertEqual(result["status"], "planned")
            self.assertFalse(result["deletion_performed"])
            self.assertEqual(result["removed"], 0)
            self.assertEqual(result["candidate_count"], 1)
            self.assertEqual(result["protected_count"], 3)
            self.assertGreater(result["estimated_reclaimable_bytes"], 0)
            for label in (
                "first-failure", "latest-full", "later-failure", "expired-pass"
            ):
                self.assertTrue((root / f"{label}.json").is_file())
                self.assertTrue((root / f"{label}.log").is_file())


    def test_partial_or_nonzero_result_is_never_reused_as_success(self) -> None:
        module = load_module()
        now = datetime(2026, 9, 4, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            base = {
                "schema": module.SCHEMA,
                "evidence_key": "d" * 64,
                "status": "passed",
                "ended_at": now.isoformat(),
            }
            for label, changes in (
                ("partial", {"partial": True}),
                ("nonzero", {"exit_code": 1}),
                ("incomplete", {"result": {"complete": False, "verdict": "passed"}}),
                ("failed-result", {"result": {"complete": True, "verdict": "failed"}}),
            ):
                (root / f"{label}.json").write_text(
                    json.dumps({**base, "run_id": label, **changes}),
                    encoding="utf-8",
                )
            self.assertIsNone(
                module.reusable_record(root, "d" * 64, current=now)
            )

    def test_plan_exposes_impact_graph_scope_and_only_verified_experience_strategy(self) -> None:
        module = load_module()
        experience_script = ROOT / "scripts" / "kb" / "agent-experience.py"
        spec = importlib.util.spec_from_file_location("test_evidence_experience", experience_script)
        assert spec is not None and spec.loader is not None
        experience = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(experience)
        with tempfile.TemporaryDirectory() as name:
            home = Path(name)
            record = experience.build_record(
                task_id="task",
                run_id="run",
                project_id="project",
                session_id="session",
                task_instance_id="lane",
                problem_type="test_selection self repair",
                symptom="scripts kb self repair",
                handling="run focused regression",
                outcome="verified",
                result="tests passed",
                evidence=[],
                source_summary="managed summary",
                occurred_at=datetime.now(timezone.utc).isoformat(),
                recommended_tests=["tests.test_agent_experience"],
                affected_components=["scripts/kb/self-repair.py"],
            )
            experience.record(home, record)
            with (
                mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(home)}, clear=False),
                mock.patch.object(
                    module,
                    "changed_paths",
                    return_value=["scripts/kb/self-repair.py"],
                ),
                mock.patch.object(module, "_git", return_value="a" * 40 + "\n"),
            ):
                selected = module.plan("dev")

        self.assertEqual(selected["risk"], "small")
        self.assertEqual(selected["scope"]["selection"], "impact_graph")
        self.assertIn(
            "tests.test_self_repair",
            selected["impact_graph"]["scripts/kb/self-repair.py"],
        )
        self.assertIn("tests.test_agent_experience", selected["tests"])
        self.assertEqual(
            selected["experience_recall"]["strategy"]["source"],
            "verified_experience",
        )

    def test_installer_impact_mapping_names_the_current_test_module(self) -> None:
        module = load_module()
        with (
            mock.patch.object(
                module,
                "changed_paths",
                return_value=["scripts/release/install_codex_plugin.py"],
            ),
            mock.patch.object(module, "_git", return_value="a" * 40 + "\n"),
        ):
            selected = module.plan("dev", requested="medium")

        self.assertEqual(
            selected["tests"],
            [],
        )
        self.assertEqual(selected["risk"], "refactor")


if __name__ == "__main__":
    unittest.main()
