"""Three-phase scheduler changes, using real journals and disposable effects."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import xml.etree.ElementTree as ET

from tests.test_windows_scheduler_transaction import Backend, Crash, GENERATION
from tests.test_windows_scheduler_contract import task
import install_transaction_journal as journal
import windows_scheduler as scheduler
import windows_scheduler_transaction as participant
import windows_scheduler_install as controller


class WindowsSchedulerFlowTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.before = scheduler.snapshot([
            task("Sulde-Codex-Harvest", argument="old"),
            task("Sulde-Daily-Distill", enabled=False, state="Disabled", argument="old"),
            task("Sulde-Status-Refresh", argument="old"),
        ])
        self.after = scheduler.snapshot([
            task(name, enabled=name == "Sulde-Codex-Harvest",
                 state="Ready" if name == "Sulde-Codex-Harvest" else "Disabled", argument="new")
            for name in scheduler.DESIRED_LABELS
        ])
        self.flow = participant.prepare_flow(self.before, self.after, generation=GENERATION)
        descriptor = {
            "transaction_id": "c" * 32, "old_generation": "old:" + "0" * 64,
            "new_generation": GENERATION,
            "artifact": {"path": str(self.root / "artifact")},
            "runtime": {"path": str(self.root / "runtime")},
            "registry": {"codex_command": str(self.root / "fake-codex")},
            "launcher": {"path": str(self.root / "launcher")},
            "deployment": {"path": str(self.root / "deployment.json")},
            "installed_tree": {"path": str(self.root / "plugin")},
            "expected_postconditions": {"provider": "codex", "platform": "windows",
                "generation": GENERATION, "windows_scheduler_flow": self.flow},
        }
        self.tx = journal.begin_transaction(self.root / ".install-recovery", descriptor, snapshot_paths=())
        self.tx.append("prepared")
        self.backend = Backend(self.before["tasks"])

    def apply(self, component, **kwargs):
        self.tx.append(participant.forward_phase(component))
        result = participant.apply(self.tx, backend=self.backend, component=component, **kwargs)
        self.tx.append({"quiesce": "scheduler_quiesced", "reconcile": "scheduler_reconciled",
                        "activate": "scheduler_activated"}[component])
        return result

    def rollback(self, component):
        if self.tx.stage != "rollback_started":
            self.tx.append("rollback_started")
        return participant.restore(self.tx, backend=self.backend, component=component)

    def test_native_default_namespace_flow_validates_in_a_fresh_process(self):
        namespace = "http://schemas.microsoft.com/windows/2004/02/mit/task"
        with mock.patch.dict(ET._namespace_map):
            ET.register_namespace("", namespace)
            flow = participant.prepare_flow(self.before, self.after, generation=GENERATION)
        raw = json.dumps(flow, sort_keys=True)
        scripts = Path(participant.__file__).resolve().parent
        source = ("import json,sys\n"
                  f"sys.path.insert(0,{str(scripts)!r})\n"
                  "import windows_scheduler_transaction as participant\n"
                  "flow=json.loads(sys.stdin.read())\n"
                  "assert participant.validate_flow(flow)==flow\n"
                  "print('verified')\n")
        result = subprocess.run([sys.executable, "-B", "-c", source], input=raw,
            text=True, encoding="utf-8", capture_output=True, timeout=10,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0, errors="replace")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "verified")
        self.assertEqual(json.dumps(flow, sort_keys=True), raw)

    def test_unrelated_namespace_registration_does_not_rewrite_a_sealed_flow(self):
        namespace = "http://schemas.microsoft.com/windows/2004/02/mit/task"
        with mock.patch.dict(ET._namespace_map):
            ET.register_namespace("", namespace)
            flow = participant.prepare_flow(self.before, self.after, generation=GENERATION)
            original = copy.deepcopy(flow)
            ET.register_namespace("unrelated", namespace)
            self.assertEqual(participant.validate_flow(flow), original)
        self.assertEqual(flow, original)

    def test_quiesce_install_disabled_activate_only_previously_enabled(self):
        self.apply("quiesce")
        self.assertEqual(self.backend.observe(), self.flow["quiesced"])
        self.assertTrue(all(not row["enabled"] for row in self.backend.rows))
        self.apply("reconcile")
        self.assertEqual(self.backend.observe(), self.flow["suspended"])
        self.assertTrue(all(not row["enabled"] for row in self.backend.rows))
        self.apply("activate")
        self.assertEqual(self.backend.observe(), self.after)
        self.assertEqual([r["name"] for r in self.backend.rows if r["enabled"]], ["Sulde-Codex-Harvest"])
        for name in ("quiesce", "reconcile", "activate"):
            self.assertTrue((self.tx.transaction_root / ("windows-scheduler-" + name) / "applied.json").is_file())

    def test_rollback_suspends_new_before_files_and_resumes_old_only_last(self):
        for component in ("quiesce", "reconcile", "activate"):
            self.apply(component)
        self.rollback("activate")
        self.assertEqual(self.backend.observe(), self.flow["suspended"])
        self.rollback("reconcile")
        self.assertEqual(self.backend.observe(), self.flow["quiesced"])
        # The caller must restore old files here, before resuming old tasks.
        self.rollback("quiesce")
        self.assertEqual(self.backend.observe(), self.before)

    def test_cannot_skip_quiescence_or_apply_wrong_component(self):
        self.tx.append("scheduler_reconcile_started")
        with self.assertRaisesRegex(scheduler.SchedulerError, "quiesc"):
            participant.apply(self.tx, backend=self.backend, component="reconcile")
        self.assertEqual(self.backend.calls, [])

    def test_flow_cannot_enable_new_task_or_forge_intermediate_xml(self):
        rows = copy.deepcopy(self.after["tasks"])
        rows[2] = task(rows[2]["name"], argument="new")
        with self.assertRaises(scheduler.SchedulerError):
            participant.prepare_flow(self.before, scheduler.snapshot(rows), generation=GENERATION)
        bad = copy.deepcopy(self.flow)
        bad["quiesced"] = self.before
        with self.assertRaises(scheduler.SchedulerError):
            participant.validate_flow(bad)

    def test_partial_acknowledged_quiescence_restores_exact_old_state(self):
        self.backend.reject_at = 1
        self.tx.append("scheduler_quiesce_started")
        with self.assertRaises(participant.NoMutation):
            participant.apply(self.tx, backend=self.backend, component="quiesce")
        self.backend.reject_at = None
        self.rollback("quiesce")
        self.assertEqual(self.backend.observe(), self.before)

    def test_lost_quiescence_reply_retains_evidence_and_forbids_retry(self):
        def fail(point):
            if point == "operation.0.after_effect":
                raise Crash()
        self.tx.append("scheduler_quiesce_started")
        with self.assertRaises(Crash):
            participant.apply(self.tx, backend=self.backend, component="quiesce", failpoint=fail)
        with self.assertRaisesRegex(scheduler.SchedulerError, "unknown"):
            participant.apply(self.tx, backend=self.backend, component="quiesce")
        with self.assertRaisesRegex(scheduler.SchedulerError, "unknown"):
            self.rollback("quiesce")
        self.assertEqual(len(self.backend.calls), 1)
        self.assertTrue(self.tx.active_path.is_file())

    def test_component_receipts_cannot_be_replayed_across_roles(self):
        self.apply("quiesce")
        self.apply("reconcile")
        source = self.tx.transaction_root / "windows-scheduler-quiesce" / "applied.json"
        target = self.tx.transaction_root / "windows-scheduler-reconcile" / "applied.json"
        target.write_bytes(source.read_bytes())
        self.tx.append("rollback_started")
        with self.assertRaisesRegex(scheduler.SchedulerError, "receipt"):
            participant.restore(self.tx, backend=self.backend, component="reconcile")

    def factory(self, transaction, *, component, transport):
        self.assertEqual(transaction.transaction_id, self.tx.transaction_id)
        participant.plan_for(transaction.descriptor["expected_postconditions"], component)
        return self.backend

    def test_parent_controller_recovery_replay_never_rewrites_after_old_tasks_resume(self):
        for component in ("quiesce", "reconcile", "activate"):
            controller.advance(self.tx, component, transport=None, backend_factory=self.factory)
        self.tx.append("rollback_started")
        outcome = controller.restore_before_files(self.tx, transport=None, backend_factory=self.factory)
        self.assertFalse(outcome["files_untouched"])
        self.assertEqual(self.backend.observe(), self.flow["quiesced"])
        calls = len(self.backend.calls)
        controller.restore_before_files(self.tx, transport=None, backend_factory=self.factory)
        self.assertEqual(len(self.backend.calls), calls)
        controller.restore_after_files(self.tx, transport=None, backend_factory=self.factory)
        calls = len(self.backend.calls)
        outcome = controller.restore_before_files(self.tx, transport=None, backend_factory=self.factory)
        self.assertTrue(outcome["files_untouched"])
        self.assertEqual(len(self.backend.calls), calls)
        self.assertEqual(self.backend.observe(), self.before)

    def test_early_failure_cannot_resume_old_task_until_old_files_verify(self):
        self.backend.reject_at = 1
        with self.assertRaises(participant.NoMutation):
            controller.advance(self.tx, "quiesce", transport=None, backend_factory=self.factory)
        self.tx.append("rollback_started")
        calls = len(self.backend.calls)
        with self.assertRaisesRegex(scheduler.SchedulerError, "old files"):
            controller.restore_before_files(self.tx, transport=None, backend_factory=self.factory,
                                            verify_old_state=lambda: False)
        self.assertEqual(len(self.backend.calls), calls)
        self.backend.reject_at = None
        outcome = controller.restore_before_files(self.tx, transport=None, backend_factory=self.factory,
                                                   verify_old_state=lambda: True)
        self.assertTrue(outcome["files_untouched"])
        self.assertEqual(self.backend.observe(), self.before)

    def test_running_actor_after_quiesce_ack_blocks_switch_without_termination(self):
        def start_actor(backend):
            backend.rows[0]["state"] = "Running"
        self.backend.after_write = start_actor
        with self.assertRaises(scheduler.SchedulerError):
            controller.advance(self.tx, "quiesce", transport=None, backend_factory=self.factory)
        self.assertEqual(self.tx.stage, "scheduler_quiesce_started")
        self.assertEqual(len(self.backend.calls), 1)

    def test_unknown_activation_effect_blocks_file_rollback(self):
        for component in ("quiesce", "reconcile"):
            controller.advance(self.tx, component, transport=None, backend_factory=self.factory)
        def fail(point):
            if point == "operation.0.after_effect":
                raise Crash()
        with self.assertRaises(Crash):
            controller.advance(self.tx, "activate", transport=None, backend_factory=self.factory, failpoint=fail)
        self.tx.append("rollback_started")
        calls = len(self.backend.calls)
        with self.assertRaisesRegex(scheduler.SchedulerError, "unknown"):
            controller.restore_before_files(self.tx, transport=None, backend_factory=self.factory)
        self.assertEqual(len(self.backend.calls), calls)


if __name__ == "__main__":
    unittest.main()
