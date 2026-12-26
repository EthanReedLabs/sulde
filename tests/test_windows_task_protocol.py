from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests.windows_task_fixture import RunnerFixture


class WindowsTaskProtocolTests(unittest.TestCase):
    def test_inventory_and_launcher_version_match_current_producers(self):
        root = Path(__file__).resolve().parents[1]
        sys.path.insert(0, str(root / "scripts/kb"))
        sys.path.insert(0, str(root / "scripts/release"))
        import windows_scheduler
        import launcher_contract
        with tempfile.TemporaryDirectory() as directory:
            f = RunnerFixture(Path(directory))
            self.assertEqual(set(f.owner["managed_labels"]), set(windows_scheduler.DESIRED_LABELS))
            self.assertEqual(f.launcher["spec_version"], launcher_contract.SPEC_VERSION)
            self.assertEqual(f.module["LAUNCHER_SPEC_VERSION"], launcher_contract.SPEC_VERSION)

    def test_other_launcher_versions_refuse_before_child_execution(self):
        for version in (13, 15, "14", True):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as directory:
                fixture = RunnerFixture(Path(directory))
                fixture.launcher["spec_version"] = version
                fixture.write()
                self.assert_refused(fixture, "spec_version")

    def run_child(self, fixture, job="harvest", command=None):
        env = {**os.environ, "SULDE_HOME": str(fixture.root / ".sulde"),
               "SULDE_KB_HOME": str(fixture.kb), "LLM_API_KEY": "not-for-child"}
        env.pop("SULDE_LAUNCHER_HOME", None)
        return subprocess.run(command or fixture.command(job), env=env,
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)

    def assert_refused(self, fixture, reason, **kwargs):
        result = self.run_child(fixture, **kwargs)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn(reason, result.stderr)
        self.assertFalse(fixture.counter.exists(), "refused task nevertheless launched")

    def test_current_three_task_generation_in_both_layouts(self):
        for neutral in (False, True):
            with self.subTest(neutral=neutral), tempfile.TemporaryDirectory() as directory:
                fixture = RunnerFixture(Path(directory), neutral=neutral)
                before = fixture.module["runtime_tree_digest"](fixture.runtime)
                for job in ("harvest", "embed", "distill"):
                    result = self.run_child(fixture, job)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    observed = json.loads(result.stdout)
                    self.assertEqual(observed["bytecode"], "1")
                    self.assertEqual(observed["provider"], "codex")
                    self.assertFalse(observed["secret"])
                self.assertEqual(before, fixture.module["runtime_tree_digest"](fixture.runtime))

    def test_disabled_task_is_not_execution_authority(self):
        with tempfile.TemporaryDirectory() as directory:
            f = RunnerFixture(Path(directory))
            f.owner["disabled_labels"] = ["Sulde-Daily-Distill"]
            f.owner["task_readback"][1]["enabled"] = False
            f.write()
            self.assert_refused(f, "disabled", job="distill")

    def test_provider_cli_and_native_bytes_must_match_sealed_owner(self):
        for variant in ("cli", "owner", "bytes", "authority"):
            with self.subTest(variant=variant), tempfile.TemporaryDirectory() as directory:
                f = RunnerFixture(Path(directory))
                command = f.command()
                if variant == "cli":
                    command[-2] = str(f.root / "different.exe")
                elif variant == "owner":
                    f.owner["executable"] = str(f.root / "different.exe")
                elif variant == "bytes":
                    f.executable.write_bytes(b"changed")
                else:
                    f.deployment["native_runtime_authority"]["runtime_generation"] = "stale"
                f.write()
                result = self.run_child(f, command=command)
                self.assertEqual(result.returncode, 2, result.stderr)
                reason = {"cli": "differs from task request", "owner": "task action binding drifted",
                          "bytes": "executable bytes drifted", "authority": "authority seal differs"}[variant]
                self.assertIn(reason, result.stderr)
                self.assertFalse(f.counter.exists())

    def test_incomplete_deployment_and_corrupt_fences_refuse_children(self):
        for marker in (".deployment.lock", ".generation-switch-fence.json",
                       ".install-recovery/active.json", "degraded"):
            with self.subTest(marker=marker), tempfile.TemporaryDirectory() as directory:
                f = RunnerFixture(Path(directory))
                if marker == "degraded":
                    f.deployment.update(status="installed_degraded", operational_ready=False)
                    f.owner.update(installation_status="installed_degraded", operational_ready=False)
                    f.write()
                else:
                    path = f.kb / marker
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(b"corrupt, not permission to proceed")
                self.assert_refused(f, "not admitted")

    def test_second_validation_is_under_lease_and_precedes_child(self):
        with tempfile.TemporaryDirectory() as directory:
            f = RunnerFixture(Path(directory))
            run_job = f.module["run_job"]
            globals_ = run_job.__globals__
            calls = []
            original_resolve = globals_["resolve_runtime"]

            def resolve(*args, **kwargs):
                calls.append("validate")
                if len(calls) == 2:
                    self.assertTrue(list((f.kb / ".windows-scheduler-admission").glob("task-*.json")))
                return original_resolve(*args, **kwargs)

            def child(*args):
                calls.append("child")
                sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts/kb"))
                import windows_scheduler_admission as leases
                with self.assertRaisesRegex(RuntimeError, "lease is busy"):
                    with leases.admission(f.kb, deployment=True):
                        self.fail("install overlapped running child")
                return 0

            with mock.patch.dict(globals_, {"KB_HOME": f.kb, "resolve_runtime": resolve,
                                           "_run_admitted_job": child}):
                self.assertEqual(run_job("harvest", "codex", f.executable, f.runtime,
                                         f.generation, f.runner_sha), 0)
            self.assertEqual(calls, ["validate", "validate", "child"])
            self.assertEqual(list((f.kb / ".windows-scheduler-admission").glob("task-*.json")), [])

    def test_generation_drift_before_second_validation_refuses_child(self):
        with tempfile.TemporaryDirectory() as directory:
            f = RunnerFixture(Path(directory))
            run_job = f.module["run_job"]
            globals_ = run_job.__globals__
            original_resolve = globals_["resolve_runtime"]
            validations = []

            def resolve(*args, **kwargs):
                validations.append(True)
                if len(validations) == 2:
                    f.owner["generation"] = "changed-between-check-and-lease"
                    f.write()
                return original_resolve(*args, **kwargs)

            with mock.patch.dict(globals_, {"KB_HOME": f.kb, "resolve_runtime": resolve}), \
                    mock.patch.dict(globals_, {"_run_admitted_job": mock.Mock(side_effect=AssertionError("child ran"))}):
                with self.assertRaisesRegex(RuntimeError, "owner envelope generation"):
                    run_job("harvest", "codex", f.executable, f.runtime, f.generation, f.runner_sha)
            self.assertEqual(len(validations), 2)
            self.assertFalse(f.counter.exists())

    def test_verify_staged_does_not_create_kb_home_even_on_error(self):
        with tempfile.TemporaryDirectory() as directory:
            f = RunnerFixture(Path(directory))
            absent = f.root / "must-stay-absent"
            command = [sys.executable, "-B", str(f.runner), "--kb-home", str(absent),
                       "--runtime-root", str(f.runtime), "verify-staged"]
            result = self.run_child(f, command=command)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(absent.exists())
            (f.runtime / "scripts/kb/codex-harvest.py").write_text("changed", encoding="utf-8")
            result = self.run_child(f, command=command)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertFalse(absent.exists())

    def test_runtime_helpers_do_not_execute_before_tree_is_verified(self):
        with tempfile.TemporaryDirectory() as directory:
            f = RunnerFixture(Path(directory))
            marker = f.root / "unverified-helper-ran"
            (f.runtime / "scripts/kb/sulde_paths.py").write_text(
                f"from pathlib import Path\nPath({str(marker)!r}).touch()\n", encoding="utf-8")
            self.assert_refused(f, "runtime bytes")
            self.assertFalse(marker.exists())

    def _reseal_fixture(self, fixture: RunnerFixture) -> None:
        from tests.windows_task_fixture import authority
        digest = fixture.module["runtime_tree_digest"](fixture.runtime)
        fixture.generation = "1.2.3+fixture:" + digest
        native = authority(fixture.runtime, fixture.generation, fixture.executable)
        fixture.delivery.update(runtime_tree_sha256=digest, generation=fixture.generation)
        fixture.deployment.update(
            runtime_tree_sha256=digest, generation=fixture.generation,
            native_runtime_authority=native,
            native_runtime_authority_sha256=native["authority_sha256"],
        )
        fixture.owner.update(runtime_tree_sha256=digest, generation=fixture.generation)
        for row in fixture.owner["task_readback"]:
            job = {"Sulde-Codex-Harvest": "harvest", "Sulde-Daily-Distill": "distill", "Sulde-Memory-Embed": "embed"}[row["task_name"]]
            row.update(generation=fixture.generation, action_arguments=fixture.action(job))
        fixture.launcher.update(runtime_tree_sha256=digest, generation=fixture.generation)
        fixture.write()

    def test_harvest_runs_agy_harvest_fail_soft_and_skips_when_brain_root_absent(self):
        with tempfile.TemporaryDirectory() as directory:
            f = RunnerFixture(Path(directory))
            agy_marker = f.root / "agy-harvest-ran.json"
            brain_root = f.root / "agy-brain"
            brain_root.mkdir()
            agy_script = f.runtime / "scripts/kb/agy-harvest.py"
            agy_script.write_text(
                "import json, os\nfrom pathlib import Path\n"
                f"Path({str(agy_marker)!r}).write_text(json.dumps({{"
                "'provider': os.environ.get('SULDE_HOST_PROVIDER'), "
                "'kb': os.environ.get('SULDE_KB_HOME'), "
                "'bytecode': os.environ.get('PYTHONDONTWRITEBYTECODE'), "
                "'brain': os.environ.get('SULDE_AGY_BRAIN_ROOT'), "
                "'secret': 'LLM_API_KEY' in os.environ}), encoding='utf-8')\n"
                "print(json.dumps({'source_host': 'agy', 'entries_inserted': 2}))\n",
                encoding="utf-8",
            )
            self._reseal_fixture(f)
            base_env = {
                **os.environ,
                "SULDE_HOME": str(f.root / ".sulde"),
                "SULDE_KB_HOME": str(f.kb),
                "LLM_API_KEY": "not-for-child",
            }
            base_env.pop("SULDE_LAUNCHER_HOME", None)

            # 1) Brain root absent -> skips AGY harvest cleanly while Codex harvest succeeds.
            absent_env = {**base_env, "SULDE_AGY_BRAIN_ROOT": str(f.root / "no-such-brain")}
            res_skip = subprocess.run(
                f.command("harvest"), env=absent_env, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=30,
            )
            self.assertEqual(res_skip.returncode, 0, res_skip.stderr)
            self.assertEqual(json.loads(res_skip.stdout)["provider"], "codex")
            self.assertFalse(agy_marker.exists())

            # 2) Brain root present -> invokes AGY harvest incrementally and logs stdout.
            present_env = {**base_env, "SULDE_AGY_BRAIN_ROOT": str(brain_root)}
            res_ok = subprocess.run(
                f.command("harvest"), env=present_env, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=30,
            )
            self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
            self.assertEqual(json.loads(res_ok.stdout)["provider"], "codex")
            self.assertTrue(agy_marker.is_file())
            meta = json.loads(agy_marker.read_text(encoding="utf-8"))
            self.assertEqual(meta["provider"], "agy")
            self.assertEqual(meta["kb"], str(f.kb))
            self.assertEqual(meta["bytecode"], "1")
            self.assertEqual(meta["brain"], str(brain_root))
            self.assertFalse(meta["secret"])
            self.assertIn("entries_inserted", (f.kb / "agy-harvest.stdout.log").read_text(encoding="utf-8"))

            # 3) AGY harvest nonzero exit -> logged fail-soft, Codex harvest still exits 0.
            agy_script.write_text("import sys\nprint('agy boom', file=sys.stderr)\nraise SystemExit(7)\n", encoding="utf-8")
            self._reseal_fixture(f)
            res_fail = subprocess.run(
                f.command("harvest"), env=present_env, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=30,
            )
            self.assertEqual(res_fail.returncode, 0, res_fail.stderr)
            self.assertEqual(json.loads(res_fail.stdout)["provider"], "codex")
            stderr_log = (f.kb / "agy-harvest.stderr.log").read_text(encoding="utf-8")
            self.assertIn("agy boom", stderr_log)
            self.assertIn("agy-harvest exited 7", stderr_log)


if __name__ == "__main__":
    unittest.main()
