from __future__ import annotations

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from sulde.advisory import guardian, hygiene_metrics
from sulde.hygiene import HygieneConfigError, load_config
from sulde.hygiene.cli import main as cli_main
from sulde.hygiene.upgrade import inspect_symlink_path_eq, prepare_legacy_host_sandbox
from sulde.loader import load_runtime_module

for _m in (
    "engineering_contract",
    "platform_runtime",
    "reuse_languages",
    "requirement_projection",
    "goal_feedback",
    "requirement_evidence",
    "task_context",
    "prediction_checkpoint",
    "verification_plan",
    "fleet",
):
    load_runtime_module(f"scripts/kb/{_m}.py", name=_m)
if os.name == "nt":
    load_runtime_module("scripts/kb/windows_source_io.py", name="windows_source_io")

from engineering_contract import EvaluationBudget
import fleet
import requirement_evidence
import task_context
import verification_plan
engineering_entry = load_runtime_module("scripts/kb/engineering_entry.py", name="engineering_entry")
sulde_status = load_runtime_module("scripts/kb/sulde-status.py", name="sulde_status_test_mod")


class HygieneUpgradeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="hygiene-upgrade-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "_sulde_home"
        self.home.mkdir()

    def _write(self, rel: str, text: str) -> None:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    def test_state_paths_and_ddl_markers_escalate_verification_plan_to_refactor(self) -> None:
        self._write(".sulde-config.yaml", "hygiene:\n  upgrade_contract:\n    state_paths:\n      - state/migrations/**\n")
        self._write("state/migrations/v2.py", "def run(): return True\n")
        self._write("app/store.py", "SQL = 'ALTER TABLE entries ADD COLUMN tag TEXT'\n")
        self._write("app/pure.py", "def add(a, b): return a + b\n")

        p1 = verification_plan.plan(["state/migrations/v2.py"], {"state/migrations/v2.py": ["tests/t.py"]}, "small", root=self.root)
        self.assertEqual(p1["risk"], "refactor")
        self.assertTrue(any(r["reason"] == "persistent_state_or_upgrade_boundary" for r in p1["reasons"]))

        p2 = verification_plan.plan(["app/store.py"], {"app/store.py": ["tests/t.py"]}, "small", root=self.root)
        self.assertEqual(p2["risk"], "refactor")
        self.assertTrue(any(r["reason"] == "persistent_state_or_upgrade_boundary" for r in p2["reasons"]))

        p3 = verification_plan.plan(["app/pure.py"], {"app/pure.py": ["tests/t.py"]}, "small", root=self.root)
        self.assertEqual(p3["risk"], "small")

    def test_symlink_unsafe_path_eq_flags_unresolved_and_accepts_resolved(self) -> None:
        bad = "def same(home_dir, root_dir, file_path):\n    if home_dir == root_dir:\n        return True\n    return file_path.startswith(root_dir)\n"
        good = "import os\ndef same(home_dir, root_dir, file_path):\n    if home_dir.resolve() == root_dir.resolve():\n        return True\n    return os.path.realpath(file_path).startswith(os.path.realpath(root_dir))\n"
        bad_findings = inspect_symlink_path_eq("app/paths_check.py", bad)
        self.assertEqual(len(bad_findings), 2)
        self.assertTrue(all(f.kind == "symlink_unsafe_path_eq" for f in bad_findings))
        self.assertEqual(inspect_symlink_path_eq("app/paths_check.py", good), [])

    def test_upgrade_verify_command_uses_command_fingerprint_trust(self) -> None:
        sentinel = self.root / "upgraded.txt"
        py = sys.executable.replace("\\", "/")
        code = f"from pathlib import Path; Path({str(sentinel)!r}).write_text('ok')"
        self._write(".sulde-config.yaml", f"hygiene:\n  upgrade_contract:\n    verify_command: [{py!r}, '-c', {code!r}]\n")

        with mock.patch.dict(os.environ, {"SULDE_HOME": str(self.home)}):
            self.assertEqual(cli_main(["check", "--root", str(self.root), "--structure"]), 0)
            self.assertFalse(sentinel.exists())

            buf = io.StringIO()
            with mock.patch("sys.stdout", buf):
                rc = cli_main(["run-trusted", "--root", str(self.root), "--upgrade", "--json"])
            self.assertEqual(rc, 1)
            self.assertEqual(json.loads(buf.getvalue())["results"][0]["error"], "untrusted_or_modified_command")

            self.assertEqual(cli_main(["run-trusted", "--root", str(self.root), "--upgrade", "--trust-config", "--save-trust"]), 0)
            self.assertTrue(sentinel.exists())
            sentinel.unlink()

            # Tamper command -> refused immediately
            self._write(".sulde-config.yaml", f"hygiene:\n  upgrade_contract:\n    verify_command: [{py!r}, '-c', {code + ' '!r}]\n")
            self.assertEqual(cli_main(["run-trusted", "--root", str(self.root), "--upgrade"]), 1)
            self.assertFalse(sentinel.exists())

    def test_prepare_legacy_host_sandbox_idempotent_two_runs(self) -> None:
        snap = self.root / "legacy_snap"
        info = prepare_legacy_host_sandbox(snap, symlink_home=True, full_rotated_logs=8)
        logs = sorted((info["real_home"] / "advisory").glob("observations.*.jsonl"))
        self.assertEqual(len(logs), 8)
        pre_hashes = {p.name: p.read_bytes() for p in logs}
        legacy_bytes = (info["real_home"] / "legacy-state.json").read_bytes()
        self.assertTrue((info["home"] / "legacy-state.json").is_file())

        proj = self.root / "sandbox_proj"
        (proj / "src").mkdir(parents=True)
        (proj / "src/app.py").write_text("def run():\n    return 1\n", encoding="utf-8")
        (proj / ".sulde-config.yaml").write_text("hygiene:\n  max_file_lines: 800\n", encoding="utf-8")

        env = {
            "HOME": str(info["home"]),
            "SULDE_HOME": str(info["home"]),
            "SULDE_KB_HOME": str(info["home"]),
            "SULDE_NOTIFY": "off",
        }
        baselines = []
        reports = []
        with mock.patch.dict(os.environ, env, clear=False):
            if info["symlink_created"]:
                # Safe advisory log writer rejects symlinked home roots
                self.assertFalse(hygiene_metrics.record_edit_adoption("s-upg", "src/app.py", home=info["home"]))
            for _ in range(2):
                self.assertEqual(cli_main(["update-baseline", "--root", str(proj)]), 0)
                baselines.append((proj / ".sulde-hygiene-baseline.json").read_text(encoding="utf-8"))
                self.assertEqual(cli_main(["check", "--root", str(proj), "--ratchet"]), 0)
                guardian.observe(
                    {"session_id": "s-upg", "tool_name": "Write", "tool_input": {"file_path": "src/app.py"}},
                    "PostToolUse",
                    home=info["real_home"],
                )
                self.assertTrue(
                    hygiene_metrics.record_edit_adoption("s-upg", "src/app.py", home=info["real_home"])
                )
                reports.append(hygiene_metrics.summarize_adoption(home=info["real_home"]))

        self.assertEqual(baselines[0], baselines[1])
        self.assertEqual(reports[0]["corrupt_lines"], 0)
        self.assertEqual(reports[1]["corrupt_lines"], 0)
        self.assertEqual(reports[1]["total_observed_edits"], 2)
        if not info["symlink_created"]:
            self.assertEqual(info["home"], info["real_home"])
        post_logs = sorted((info["real_home"] / "advisory").glob("observations.*.jsonl"))
        self.assertEqual({p.name: p.read_bytes() for p in post_logs}, pre_hashes)
        self.assertEqual((info["real_home"] / "legacy-state.json").read_bytes(), legacy_bytes)

    def test_state_paths_rejects_bare_strings_and_rejects_symlink_config_and_parent_dirs(self) -> None:
        self._write("src/main.py", "def main():\n    return 1\n")
        base_facts = {
            "context": {"status": "located", "coverage": "complete", "inventory_complete": True, "omitted_paths": [], "stale_paths": [], "diff": {"status": "observed", "changed_paths": []}, "graph": {"status": "located", "edges": []}},
            "requirements": {"status": "ok", "requirements": []},
            "checkpoint": {"status": "not_requested"},
        }
        for bad in ("src/main.py", b"src/main.py", ["src/main.py", 123]):
            with self.assertRaisesRegex(ValueError, "invalid state_paths"):
                verification_plan.plan(["src/main.py"], {}, root=self.root, state_paths=bad)  # type: ignore[arg-type]
            with self.assertRaisesRegex(ValueError, "invalid state_paths"):
                verification_plan.plan_from_facts({"paths": ["src/main.py"]}, base_facts, root=self.root, state_paths=bad)  # type: ignore[arg-type]
            with self.assertRaisesRegex(ValueError, "invalid state_paths"):
                verification_plan.assemble(self.root, {"paths": ["src/main.py"], "state_paths": bad}, EvaluationBudget(time.monotonic() + 5))

        outside = self.root.parent / f"outside-hygiene-{os.getpid()}"
        outside.mkdir(exist_ok=True)
        self.addCleanup(lambda: __import__("shutil").rmtree(outside, ignore_errors=True))
        evil_cfg = outside / "evil.yaml"
        evil_cfg.write_text("hygiene:\n  upgrade_contract:\n    state_paths:\n      - src/main.py\n", encoding="utf-8")
        evil_dir = outside / "ddl_dir"
        evil_dir.mkdir(exist_ok=True)
        (evil_dir / "leak.py").write_text("SQL = 'CREATE TABLE leak (id INT)'\n", encoding="utf-8")

        try:
            os.symlink(evil_cfg, self.root / ".sulde-config.yaml")
            os.symlink(evil_dir, self.root / "linked_dir", target_is_directory=True)
        except OSError as err:
            self.skipTest(f"symlink creation unavailable: {err}")  # sulde:allow-test-change(reason=Windows unprivileged symlink skipTest replaces silent return)

        with self.assertRaises(HygieneConfigError):
            load_config(self.root)
        p_sym_cfg = verification_plan.plan(["src/main.py"], {"src/main.py": ["tests/t.py"]}, "small", root=self.root)
        self.assertEqual(p_sym_cfg["risk"], "small")
        a_sym_cfg = verification_plan.assemble(
            self.root,
            {"paths": ["src/main.py"], "consumers": {"src/main.py": ["tests/t.py"]}, "risk": "small"},
            EvaluationBudget(time.monotonic() + 5),
        )
        self.assertNotIn("persistent_state_or_upgrade_boundary", [r.get("reason") for r in a_sym_cfg["reasons"]])

        p_sym_dir = verification_plan.plan(["linked_dir/leak.py"], {"linked_dir/leak.py": ["tests/t.py"]}, "small", root=self.root)
        self.assertNotIn("persistent_state_or_upgrade_boundary", [r.get("reason") for r in p_sym_dir["reasons"]])

    def test_plan_from_facts_and_assemble_escalate_upgrade_boundary_to_refactor(self) -> None:
        self._write(".sulde-config.yaml", "hygiene:\n  upgrade_contract:\n    state_paths:\n      - state/migrations/**\n")
        self._write("state/migrations/v2.py", "def run(): return True\n")
        self._write("app/store.py", "SQL = 'ALTER TABLE entries ADD COLUMN tag TEXT'\n")
        self._write("custom/state/v1.py", "STATE = 1\n")

        base_facts = {
            "context": {"status": "located", "coverage": "complete", "inventory_complete": True, "omitted_paths": [], "stale_paths": [], "diff": {"status": "observed", "changed_paths": []}, "graph": {"status": "located", "edges": []}},
            "requirements": {"status": "ok", "requirements": []},
            "checkpoint": {"status": "not_requested"},
        }
        p_cfg = verification_plan.plan_from_facts(
            {"paths": ["state/migrations/v2.py"], "consumers": {"state/migrations/v2.py": ["tests/t.py"]}, "risk": "small"},
            base_facts,
            root=self.root,
        )
        self.assertEqual(p_cfg["risk"], "refactor")
        self.assertTrue(any(r["reason"] == "persistent_state_or_upgrade_boundary" for r in p_cfg["reasons"]))

        p_sp = verification_plan.plan_from_facts(
            {"paths": ["custom/state/v1.py"], "consumers": {"custom/state/v1.py": ["tests/t.py"]}, "risk": "small"},
            base_facts,
            state_paths=["custom/state/**"],
        )
        self.assertEqual(p_sp["risk"], "refactor")
        self.assertTrue(any(r["reason"] == "persistent_state_or_upgrade_boundary" for r in p_sp["reasons"]))

        # assemble() forwards root & params['state_paths']
        budget = EvaluationBudget(time.monotonic() + 5)
        assembled = verification_plan.assemble(
            self.root,
            {
                "paths": ["custom/state/v1.py"],
                "consumers": {"custom/state/v1.py": ["tests/t.py"]},
                "state_paths": ["custom/state/**"],
                "risk": "small",
            },
            budget,
        )
        self.assertEqual(assembled["risk"], "refactor")
        self.assertTrue(any(r["reason"] == "persistent_state_or_upgrade_boundary" for r in assembled["reasons"]))

        # Even if PyYAML is unavailable, explicit state_paths and DDL markers still escalate to refactor
        with mock.patch.dict(sys.modules, {"yaml": None}):
            no_yaml_sp = verification_plan.assemble(
                self.root,
                {"paths": ["custom/state/v1.py"], "consumers": {"custom/state/v1.py": ["tests/t.py"]}, "state_paths": ["custom/state/**"], "risk": "small"},
                EvaluationBudget(time.monotonic() + 5),
            )
            self.assertEqual(no_yaml_sp["risk"], "refactor")
            no_yaml_ddl = verification_plan.assemble(
                self.root,
                {"paths": ["app/store.py"], "consumers": {"app/store.py": ["tests/t.py"]}, "risk": "small"},
                EvaluationBudget(time.monotonic() + 5),
            )
            self.assertEqual(no_yaml_ddl["risk"], "refactor")

        # Standalone scripts/kb/engineering_entry.py without PYTHONPATH bootstraps sulde and escalates to refactor
        scripts_kb = Path(__file__).resolve().parents[1] / "scripts" / "kb"
        clean_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        clean_env["PYTHONDONTWRITEBYTECODE"] = "1"
        runner = (
            "import json, sys, time; from pathlib import Path; "
            "sys.path.insert(0, sys.argv[1]); "
            "import engineering_entry as ee; "
            "out = ee.evaluate('query', 'verification-plan', json.loads(sys.argv[3]), "
            "root=Path(sys.argv[2]), budget=ee.EvaluationBudget(time.monotonic() + 5)); "
            "print(json.dumps(out))"
        )
        for flags, rel_path in (
            (["-B"], "state/migrations/v2.py"),
            (["-S", "-B"], "app/store.py"),
        ):
            payload = json.dumps({"paths": [rel_path], "consumers": {rel_path: ["tests/t.py"]}, "risk": "small"})
            proc = subprocess.run(
                [sys.executable, *flags, "-c", runner, str(scripts_kb), str(self.root), payload],
                capture_output=True, text=True, encoding="utf-8", errors="replace", env=clean_env, timeout=15, check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            out = json.loads(proc.stdout)
            self.assertEqual(out["payload"]["risk"], "refactor")
            self.assertTrue(any(r["reason"] == "persistent_state_or_upgrade_boundary" for r in out["payload"]["reasons"]))

    def test_assemble_degrades_upgrade_boundary_on_budget_exhaustion_while_direct_helpers_propagate(self) -> None:
        self._write(".sulde-config.yaml", "hygiene:\n  max_file_lines: 800\n")
        self._write("app/pure.py", "def add(a, b): return a + b\n")

        cancelled = EvaluationBudget(time.monotonic() + 5)
        cancelled.cancel()
        reader = lambda read_root, rel, **kw: requirement_evidence.read_bytes(read_root, rel, cancelled, **kw)
        with self.assertRaises(requirement_evidence._BudgetExhausted):
            verification_plan._load_cfg_with_reader(self.root, reader)
        with self.assertRaises(requirement_evidence._BudgetExhausted):
            verification_plan._upgrade_boundary_paths(["app/pure.py"], self.root, None, reader=reader)

        original_ctx = task_context.query
        params = {"paths": ["app/pure.py"], "consumers": {"app/pure.py": ["tests/t.py"]}, "risk": "small"}
        for failure in ("observation_cancelled", "deadline_exhausted"):
            with self.subTest(failure=failure):
                clock = [0]
                budget = EvaluationBudget(1, clock=lambda: clock[0])

                def exhaust_after_context(root, query_params, current_budget):
                    out = original_ctx(root, query_params, current_budget)
                    if failure == "observation_cancelled":
                        current_budget.cancel()
                    else:
                        clock[0] = 2
                    return out

                with mock.patch.object(task_context, "query", side_effect=exhaust_after_context):
                    assembled = verification_plan.assemble(self.root, params, budget)
                self.assertEqual(assembled["risk"], "refactor")
                self.assertEqual(assembled["scope"], "full")
                self.assertTrue(assembled["assembly"].get("upgrade_boundary_stale"))
                self.assertTrue(any(r.get("reason") == "source_changed_during_assembly" for r in assembled["reasons"]))

                clock[0] = 0
                entry_budget = EvaluationBudget(1, clock=lambda: clock[0])
                with mock.patch.object(task_context, "query", side_effect=exhaust_after_context):
                    err_view = engineering_entry.safe_evaluate("query", "verification-plan", params, root=self.root, budget=entry_budget)
                self.assertEqual(err_view["schema"], "sulde-engineering-error-v1")
                self.assertEqual(err_view["observation_reason"], failure)
                self.assertEqual(err_view["observation_stage"], "publication")
                self.assertNotIn("payload", err_view)

        (self.root / ".sulde-config.yaml").unlink()
        with self.assertRaises(requirement_evidence._BudgetExhausted):
            verification_plan._upgrade_boundary_paths(["app/pure.py"], self.root, None, reader=reader)

    def test_fleet_session_start_summary_spawns_zero_git_while_collect_and_status_scan_worktrees(self) -> None:
        proj = self.root / "demo_proj"
        proj.mkdir()
        (self.home / "fleet-projects.json").write_text(json.dumps([str(proj)]), encoding="utf-8")
        empty_claude_projects = self.root / "no_claude_projects"
        empty_claude_projects.mkdir()

        env = {
            **os.environ,
            "SULDE_KB_HOME": str(self.home),
            "SULDE_CLAUDE_PROJECTS_HOME": str(empty_claude_projects),
        }
        fake_report = mock.MagicMock(conflicts=[{"path": "src/shared.py"}])
        with mock.patch.dict(os.environ, env, clear=False):
            # Windows/OS absolute path accepted in _registered_projects
            self.assertEqual(list(fleet._registered_projects(self.home)), [proj.resolve()])

            # Default collect_task_summary() (SessionStart hot path) spawns ZERO git / worktree scans
            with mock.patch.object(fleet, "scan_worktree_conflicts", side_effect=AssertionError("git scan forbidden on SessionStart")), \
                 mock.patch.object(fleet, "list_active_claims", side_effect=AssertionError("claims scan forbidden on SessionStart")):
                summary_fast = fleet.collect_task_summary()
            self.assertEqual(summary_fast, {"fleet_running": 0, "fleet_stalled": 0, "worktree_conflicts": 0})

            # sulde-status.py::read_fleet_summary() passes include_worktrees=True and reports conflicts
            with mock.patch.object(fleet, "scan_worktree_conflicts", return_value=fake_report) as scan_mock, \
                 mock.patch.object(fleet, "list_active_claims", return_value=[{"task_id": "t1"}]):
                status_fleet = sulde_status.read_fleet_summary()
                self.assertEqual(status_fleet["worktree_conflicts"], 1)
                scan_mock.assert_called_once_with(proj.resolve())

                full = fleet.collect()
                self.assertEqual(full["projects"][0]["worktree_conflicts"], ["src/shared.py"])
                self.assertEqual(full["projects"][0]["active_claims"], [{"task_id": "t1"}])
                self.assertEqual(full["summary"]["worktree_conflicts"], 1)
                rendered = "\n".join(fleet.human_lines(full))
                self.assertIn("1 worktree冲突", rendered)

            # TimeoutExpired in scan_worktree_conflicts degrades cleanly without dropping active_claims
            with mock.patch.object(fleet, "scan_worktree_conflicts", side_effect=subprocess.TimeoutExpired("git", 5)), \
                 mock.patch.object(fleet, "list_active_claims", return_value=[{"task_id": "t-keep"}]):
                item = fleet.read_project_tasks(proj.resolve(), time.time(), 1800, include_worktrees=True)
            self.assertEqual(item["worktree_conflicts"], [])
            self.assertEqual(item["active_claims"], [{"task_id": "t-keep"}])

            # JSON error fallback schemas include worktree_conflicts: 0
            buf_fleet = io.StringIO()
            with mock.patch.object(fleet, "collect", side_effect=RuntimeError("boom")), \
                 mock.patch("sys.argv", ["fleet.py", "--json"]), \
                 mock.patch("sys.stdout", buf_fleet):
                fleet.main()
            self.assertEqual(json.loads(buf_fleet.getvalue())["summary"]["worktree_conflicts"], 0)

            buf_status = io.StringIO()
            with mock.patch.object(sulde_status, "collect", side_effect=RuntimeError("boom")), \
                 mock.patch("sys.argv", ["sulde-status.py", "--json"]), \
                 mock.patch("sys.stdout", buf_status):
                sulde_status.main()
            self.assertEqual(json.loads(buf_status.getvalue())["worktree_conflicts"], 0)

    def test_standalone_load_runtime_module_resolves_lazy_siblings_without_sys_path(self) -> None:
        # Standalone regression: scripts/kb is NOT in sys.path after load_runtime_module returns.
        self._write("app/sample.py", "def run(timeout=1):\n    return timeout\n")
        clean_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        clean_env["PYTHONDONTWRITEBYTECODE"] = "1"
        runner = (
            "import json, sys; from pathlib import Path; "
            "from sulde.loader import load_runtime_module; "
            "assert not any('scripts' in p and 'kb' in p for p in sys.path); "
            "em = load_runtime_module('scripts/kb/execution_method.py'); "
            "hint = em.diagnostic_hint('修复 bug', interactive=True); "
            "assert '[Sulde 目标对齐]' in hint and 'engineering_entry.py' in hint; "
            "assert not any('scripts' in p and 'kb' in p for p in sys.path); "
            "ee = load_runtime_module('scripts/kb/engineering_entry.py'); "
            "d = ee.safe_evaluate('query', 'describe', {'guide': 'execution'}); "
            "assert d['schema'] == 'sulde-engineering-view-v1' and d['payload']['guide']['topic'] == 'execution'; "
            "vp = ee.safe_evaluate('query', 'verification-plan', {'paths': ['app/sample.py'], 'consumers': {'app/sample.py': ['tests/t.py']}}, root=Path(sys.argv[1])); "
            "assert vp['schema'] == 'sulde-engineering-view-v1' and vp['payload']['risk'] == 'medium'; "
            "diag = ee.safe_evaluate('query', 'diagnosis', {'paths': ['app/sample.py']}, root=Path(sys.argv[1])); "
            "assert diag['schema'] == 'sulde-engineering-view-v1' and diag['payload']['status'] == 'located'; "
            "assert not any('scripts' in p and 'kb' in p for p in sys.path); "
            "print(json.dumps({'ok': True, 'vp_risk': vp['payload']['risk'], 'diag_status': diag['payload']['status']}))"
        )
        proc = subprocess.run(
            [sys.executable, "-B", "-c", runner, str(self.root)],
            cwd=str(Path(__file__).resolve().parents[1]),
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=clean_env, timeout=15, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["ok"], True)

    def test_standalone_record_issue_resolves_life_health_without_pythonpath(self) -> None:
        issue_proj = self.root / "issue_proj"
        issue_proj.mkdir()
        iso_home = self.root / "issue_home"
        kb_home = iso_home / "kb"
        iso_home.mkdir()
        clean_env = {
            **{k: v for k, v in os.environ.items() if k != "PYTHONPATH"},
            "HOME": str(iso_home),
            "USERPROFILE": str(iso_home),
            "SULDE_HOME": str(iso_home / ".sulde"),
            "SULDE_KB_HOME": str(kb_home),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        runner = (
            "import json, sys; from pathlib import Path; "
            "from sulde.loader import load_runtime_module; "
            "assert not any('scripts' in p and 'kb' in p for p in sys.path); "
            "ee = load_runtime_module('scripts/kb/engineering_entry.py'); "
            "req = load_runtime_module('scripts/kb/requirement_evidence.py', name='requirement_evidence'); "
            "ti = load_runtime_module('scripts/kb/task_issues.py', name='task_issues'); "
            "root = Path(sys.argv[1]); "
            "target = ti.make_target(adapter='codex', workspace_key=req.workspace_key(root), "
            "session_id='s-r3', task_id='t-r3', task_version='v1'); "
            "out = ee.safe_evaluate('record', 'issue', {'target': target, 'request_id': 'req-r3-1', "
            "'kind': 'execution_failure', 'invariant': 'wheel-check', 'summary': 'Standalone record issue'}, root=root); "
            "assert out['schema'] == 'sulde-engineering-view-v1', out; "
            "assert out['payload']['status'] == 'recorded' and out['payload']['persisted'] is True, out; "
            "assert not any('scripts' in p and 'kb' in p for p in sys.path); "
            "print(json.dumps(out))"
        )
        proc = subprocess.run(
            [sys.executable, "-B", "-c", runner, str(issue_proj)],
            cwd=str(Path(__file__).resolve().parents[1]),
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=clean_env, timeout=20, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["schema"], "sulde-engineering-view-v1")
        self.assertEqual(payload["payload"]["status"], "recorded")
        self.assertTrue(payload["payload"]["persisted"])


if __name__ == "__main__":
    unittest.main()
