"""Real installer scheduler branch + real runner verification; native effects fake."""
from __future__ import annotations

import copy
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
import xml.etree.ElementTree as ET

from tests.test_codex_plugin_install import load_installer
from tests.test_windows_scheduler_native import Transport, desired, SID
from tests.windows_task_fixture import RunnerFixture, JOBS
import install_transaction_journal as journal
import windows_scheduler as scheduler
import windows_scheduler_transaction as participant
import windows_scheduler_install as controller
from windows_scheduler_admission import admission


class WindowsSchedulerInstallerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.f = f = RunnerFixture(self.root)
        self.installer = load_installer()
        ns = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"
        rows = []
        for row in desired()["tasks"]:
            root = ET.fromstring(row["xml"])
            action = root.find(ns + "Actions/" + ns + "Exec")
            action.find(ns + "Command").text = sys.executable
            action.find(ns + "Arguments").text = f.action(JOBS[row["name"]])
            action.find(ns + "WorkingDirectory").text = str(f.kb)
            enabled = row["name"] == "Sulde-Codex-Harvest"
            root.find(ns + "Settings/" + ns + "Enabled").text = str(enabled).lower()
            rows.append({**row, "enabled": enabled, "state": "Ready" if enabled else "Disabled",
                         "xml": ET.tostring(root, encoding="unicode")})
        self.after = scheduler.snapshot(rows)
        old = copy.deepcopy(rows[:2])
        for row in old:
            row["xml"] = row["xml"].replace("--provider-executable", "--old-provider-executable")
        self.before = scheduler.snapshot(old)
        self.flow = participant.prepare_flow(self.before, self.after, generation=f.generation)
        binding = dict(kb_home=str(f.kb), runtime_root=str(f.runtime), runner=str(f.runner),
                       runner_sha256=f.runner_sha, pythonw=sys.executable,
                       provider_executable=str(f.executable), generation=f.generation)
        launcher = f.launcher_home / "bin/.sulde-launchers.json"
        descriptor = dict(transaction_id="d" * 32, old_generation="old:" + "0" * 64,
            new_generation=f.generation, artifact={"path": str(self.root / "artifact")},
            runtime={"path": str(f.runtime)}, registry={"codex_command": "fixture"},
            launcher={"path": str(launcher)}, deployment={"path": str(f.kb / "deployment-generation.json")},
            installed_tree={"path": str(f.runtime.parent)}, expected_postconditions={
                "provider": "codex", "platform": "windows", "generation": f.generation,
                "launcher": str(launcher), "windows_scheduler_flow": self.flow,
                "windows_scheduler_binding": binding})
        snapshots = (f.runner, f.kb / "runtime-owner.json", f.kb / "deployment-generation.json", launcher)
        self.tx = journal.begin_transaction(f.kb / ".install-recovery", descriptor, snapshot_paths=snapshots)
        self.tx.append("prepared")
        self.transport = Transport(self.before["tasks"])
        self.contexts = ExitStack()
        self.addCleanup(self.contexts.close)
        self.contexts.enter_context(mock.patch.object(controller, "current_sid", return_value=SID))
        self.contexts.enter_context(mock.patch.object(controller, "transport_for", return_value=self.transport))
        self.contexts.enter_context(admission(f.kb, deployment=True))

    def reconcile(self):
        controller.advance(self.tx, "quiesce", transport=self.transport)
        self.tx.append("deployment_published")
        return self.installer._scheduler_reconcile_installed_generation(
            installed_path=self.f.runtime.parent, kb_home=self.f.kb, codex="fixture",
            deployment_lock_token="fixture", runner=self.installer.run_command, transaction=self.tx)

    def test_new_task_start_is_generated_as_local_whole_seconds_before_sealing(self):
        interpreter = self.root / "python.exe"
        interpreter.write_bytes(b"test-only interpreter identity; never launch")
        interpreter.with_name("pythonw.exe").write_bytes(b"test-only pythonw identity; never launch")
        moment = datetime(2026, 10, 28, 10, 31, 13, 925250, tzinfo=timezone.utc)
        descriptor = {"expected_postconditions": {"scheduler": {}}}
        with mock.patch("launcher_contract.runtime_interpreter", return_value=interpreter), \
             mock.patch.object(self.installer, "_delivery_generation", return_value={"generation": self.f.generation}), \
             mock.patch.object(self.installer, "_installed_native_runtime_authority", return_value={"production_codex_resolved_executable": str(self.f.executable)}), \
             mock.patch.object(self.installer, "_file_sha256", return_value="2" * 64), \
             mock.patch.object(self.installer, "datetime") as clock, \
             mock.patch.object(controller, "prepare", return_value=self.flow) as prepare:
            clock.now.return_value = moment
            self.installer._prepare_windows_scheduler(descriptor, artifact_plugin=self.f.runtime.parent,
                kb_home=self.f.kb, codex="fixture", runner=self.installer.run_command,
                actor_preflight={"windows_snapshot": self.before})
        self.assertEqual(prepare.call_args.kwargs["start_at"],
                         (moment + timedelta(minutes=5)).astimezone().isoformat(timespec="seconds"))

    def test_installer_branch_publishes_current_documents_and_verifies_real_runner(self):
        result = self.reconcile()
        self.assertTrue(result["healthy"])
        self.assertEqual(self.tx.stage, "scheduler_activated")
        self.assertEqual(scheduler.snapshot(self.transport.rows), self.after)
        self.assertEqual(result["owner"]["disabled_labels"], ["Sulde-Daily-Distill", "Sulde-Memory-Embed"])
        self.assertTrue(all(row["LastTaskResult"] is None for row in result["owner"]["task_readback"]))
        self.assertFalse(self.f.counter.exists(), "read-only verification launched a business job")
        self.assertTrue(self.tx.active_path.exists(), "helper must not commit or release its parent")

    def test_new_generation_cannot_start_business_job_while_parent_is_active(self):
        self.reconcile()
        result = self.installer.run_command(self.f.command(), check=False)
        self.assertEqual(result.returncode, 2)
        self.assertIn("not admitted", result.stderr)
        self.assertFalse(self.f.counter.exists())

    def test_late_validation_failure_restores_tasks_only_around_snapshot_restore(self):
        self.f.deployment["unsupported_future_field"] = True
        self.f.write()
        with self.assertRaisesRegex(self.installer.InstallError, "unknown"):
            self.reconcile()
        self.tx.append("rollback_started")
        controller.restore_before_files(self.tx, transport=self.transport)
        self.assertEqual(scheduler.snapshot(self.transport.rows), self.flow["quiesced"])
        self.tx.restore_snapshot()
        self.assertTrue(self.tx.verify_restored_snapshot())
        controller.restore_after_files(self.tx, transport=self.transport)
        self.assertEqual(scheduler.snapshot(self.transport.rows), self.before)
        self.assertFalse(self.f.counter.exists())

    def test_no_parent_cannot_fall_back_to_posix_installer(self):
        runner = mock.Mock(side_effect=AssertionError("must not execute external installer"))
        with self.assertRaisesRegex(self.installer.InstallError, "parent"):
            self.installer._scheduler_reconcile_installed_generation(installed_path=self.f.runtime.parent,
                kb_home=self.f.kb, codex="fixture", deployment_lock_token="fixture", runner=runner)
        runner.assert_not_called()

    def test_wrong_parent_phase_cannot_publish_runner_or_metadata(self):
        with mock.patch.object(self.installer, "_atomic_bytes") as write:
            with self.assertRaisesRegex(scheduler.SchedulerError, "phase"):
                self.installer._reconcile_windows_scheduler(self.tx, installed_path=self.f.runtime.parent,
                    kb_home=self.f.kb, runner=self.installer.run_command)
        write.assert_not_called()

    def test_deployment_uses_windows_labels_without_posix_templates(self):
        with mock.patch.object(self.installer, "_delivery_generation", return_value=self.f.delivery), \
             mock.patch.object(self.installer, "_installed_native_runtime_authority",
                               return_value=self.f.deployment["native_runtime_authority"]), \
             mock.patch.object(self.installer, "_desired_scheduler_labels", side_effect=AssertionError("POSIX")):
            result = self.installer._deployment_generation(self.f.runtime.parent, self.root / "artifact",
                plugin_tree_sha256="b" * 64, codex="fixture", runner=mock.Mock())
        self.assertEqual(result["managed_labels"], list(scheduler.DESIRED_LABELS))

    def test_windows_inventory_and_snapshot_paths_do_not_use_launchctl(self):
        with mock.patch.object(self.installer, "_loaded_sulde_labels", side_effect=AssertionError("POSIX")):
            result = self.installer._scheduler_actor_preflight(self.f.runtime, mock.Mock(), platform="windows")
        self.assertEqual(result["windows_snapshot"], self.before)
        paths = self.installer._scheduler_snapshot_targets(self.f.kb, result["desired_labels"])
        self.assertEqual(paths, (self.f.kb / "runtime-owner.json", self.f.runner))
        with self.assertRaisesRegex(self.installer.InstallError, "separate durable"):
            self.installer._quiesce_loaded_scheduler_writers(result, mock.Mock())

    def test_main_recovery_orders_task_compensation_around_real_snapshot_restore(self):
        self.reconcile()
        original_restore = self.tx.restore_snapshot
        observations = []
        def restore(*args, **kwargs):
            self.assertEqual(scheduler.snapshot(self.transport.rows), self.flow["quiesced"])
            observations.append("restore_files_while_old_tasks_disabled")
            return original_restore(*args, **kwargs)
        import codex_hook_trust
        import fixed_codex_hooks
        import current_host_migration
        self.contexts.enter_context(mock.patch.object(self.installer, "_codex_command_identity", return_value={"codex_command": "fixture"}))
        self.contexts.enter_context(mock.patch.object(self.installer, "_verify_old_registry", return_value=True))
        self.contexts.enter_context(mock.patch.object(self.installer, "_remove_transaction_aliases"))
        self.contexts.enter_context(mock.patch.object(self.installer, "_restore_preexisting_retirement_aliases"))
        self.contexts.enter_context(mock.patch.object(self.installer.plugin_config, "verify_prestate"))
        self.contexts.enter_context(mock.patch.object(self.installer.plugin_config, "verify"))
        self.contexts.enter_context(mock.patch.object(codex_hook_trust, "restore"))
        self.contexts.enter_context(mock.patch.object(fixed_codex_hooks, "restore"))
        self.contexts.enter_context(mock.patch.object(current_host_migration, "recovery_reload"))
        self.contexts.enter_context(mock.patch.object(self.tx, "restore_snapshot", side_effect=restore))
        result = self.installer._recover_transaction(self.tx, codex="fixture", runner=self.installer.run_command)
        self.assertEqual(result["status"], "recovered_old_generation")
        self.assertEqual(observations, ["restore_files_while_old_tasks_disabled"])
        self.assertEqual(self.tx.stage, "rolled_back")
        self.assertEqual(scheduler.snapshot(self.transport.rows), self.before)
        self.assertTrue(self.tx.verify_restored_snapshot())
        effects = len(self.transport.effects)
        self.installer._recover_transaction(self.tx, codex="fixture", runner=self.installer.run_command)
        self.assertEqual(len(self.transport.effects), effects)
        self.assertEqual(len(observations), 1)


if __name__ == "__main__":
    unittest.main()
