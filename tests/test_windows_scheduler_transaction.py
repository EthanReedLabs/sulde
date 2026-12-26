"""Real parent journals and disposable scheduler backends; no native task writes."""
from __future__ import annotations

import copy
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/release"))
sys.path.insert(0, str(ROOT / "scripts/kb"))
import install_transaction_journal as journal
import windows_scheduler as scheduler
import windows_scheduler_transaction as participant
from tests.test_windows_scheduler_contract import task

GENERATION = "0.2.5:" + "1" * 64


class Crash(BaseException):
    pass


class Backend:
    """Explicit compare-before-write seam, not a claim of native atomic CAS."""
    def __init__(self, rows):
        self.rows = copy.deepcopy(rows)
        self.calls = []
        self.reject_at = None
        self.bad_ack = False
        self.after_write = None

    def observe(self):
        return scheduler.snapshot(copy.deepcopy(self.rows))

    def replace(self, *, expected, operation):
        scheduler.verify_prestate(expected, self.observe())
        if self.reject_at == len(self.calls):
            raise participant.NoMutation("injected rejection before API call")
        self.calls.append(copy.deepcopy(operation))
        self.rows = [row for row in self.rows if row["name"] != operation["name"]]
        if operation["after"] is not None:
            self.rows.append(copy.deepcopy(operation["after"]))
        if self.after_write is not None:
            self.after_write(self)
        return {"schema": participant.ACK_SCHEMA,
                "operation_sha256": "0" * 64 if self.bad_ack else operation["operation_sha256"]}


class WindowsSchedulerTransactionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.before = scheduler.snapshot([
            task(enabled=False, state="Disabled", argument="old\r\ngeneration"),
            task("Sulde-Status-Refresh", enabled=False, state="Disabled"),
        ])
        self.after = scheduler.snapshot([
            task(name, enabled=False, state="Disabled", argument="new generation")
            for name in scheduler.DESIRED_LABELS
        ])
        self.plan = participant.prepare(self.before, self.after, generation=GENERATION)
        digest = "1" * 64
        self.descriptor = {
            "transaction_id": "a" * 32, "old_generation": "old:" + "0" * 64,
            "new_generation": GENERATION,
            "artifact": {"path": str(self.root / "artifact"), "tree_sha256": digest},
            "runtime": {"path": str(self.root / "runtime"), "tree_sha256": digest},
            "registry": {"codex_command": str(self.root / "fake-codex")},
            "launcher": {"path": str(self.root / "launcher")},
            "deployment": {"path": str(self.root / "deployment.json")},
            "installed_tree": {"path": str(self.root / "plugin"), "tree_sha256": digest},
            "expected_postconditions": {"provider": "codex", "platform": "windows",
                                        "generation": GENERATION, "windows_scheduler": self.plan},
        }
        self.tx = journal.begin_transaction(self.root / "recovery", self.descriptor, snapshot_paths=())
        self.tx.append("prepared")
        self.backend = Backend(self.before["tasks"])

    def start(self):
        self.tx.append("scheduler_reconcile_started")

    def rollback(self):
        self.tx = journal.load_active_transaction(self.root / "recovery")
        if self.tx.stage != "rollback_started":
            self.tx.append("rollback_started")
        return participant.restore(self.tx, backend=self.backend)

    def test_plan_seals_exact_xml_and_preserves_disabled_tasks(self):
        loaded = journal.load_active_transaction(self.root / "recovery")
        plan = loaded.descriptor["expected_postconditions"]["windows_scheduler"]
        self.assertEqual(plan["before"], self.before)
        self.assertIn("\r\n", plan["before"]["tasks"][0]["xml"])
        bad = copy.deepcopy(self.after)
        bad["tasks"][0] = task(bad["tasks"][0]["name"])
        with self.assertRaisesRegex(scheduler.SchedulerError, "enabled"):
            participant.prepare(self.before, scheduler.snapshot(bad["tasks"]), generation=GENERATION)
        damaged = copy.deepcopy(self.plan)
        damaged["before"]["tasks"][0]["xml"] += " "
        with self.assertRaises(scheduler.SchedulerError):
            participant.validate(damaged)

    def test_apply_reload_readback_and_rollback_use_one_parent(self):
        self.start()
        result = participant.apply(self.tx, backend=self.backend)
        self.assertFalse(result["execution_authorized"])
        self.assertEqual(result["status"], "tasks_verified")
        self.assertEqual(self.backend.observe(), self.after)
        self.assertEqual(len(self.backend.calls), 4)
        loaded = journal.load_active_transaction(self.root / "recovery")
        participant.apply(loaded, backend=self.backend)
        self.assertEqual(len(self.backend.calls), 4)
        self.assertEqual(self.rollback()["status"], "tasks_restored")
        self.assertEqual(self.backend.observe(), self.before)
        self.assertEqual(len(self.backend.calls), 8)
        self.assertTrue((self.tx.transaction_root / participant.STORE_NAME).is_dir())

    def test_wrong_phase_and_detached_parent_never_mutate(self):
        with self.assertRaisesRegex(scheduler.SchedulerError, "phase"):
            participant.apply(self.tx, backend=self.backend)
        self.start()
        self.tx.append("rollback_started")
        self.tx.append("rolled_back")
        self.tx.clear_active()
        with self.assertRaisesRegex(scheduler.SchedulerError, "active"):
            participant.apply(self.tx, backend=self.backend)
        self.assertEqual(self.backend.calls, [])

    def test_prestate_drift_is_rejected_before_any_write(self):
        self.start()
        self.backend.rows[0] = task(enabled=False, state="Disabled", argument="user edit")
        with self.assertRaisesRegex(scheduler.SchedulerError, "changed"):
            participant.apply(self.tx, backend=self.backend)
        self.assertEqual(self.backend.calls, [])

    def test_bad_ack_cannot_authorize_compensation(self):
        self.start()
        self.backend.bad_ack = True
        with self.assertRaisesRegex(scheduler.SchedulerError, "acknowledgement"):
            participant.apply(self.tx, backend=self.backend)
        observed = self.backend.observe()
        with self.assertRaisesRegex(scheduler.SchedulerError, "unknown"):
            self.rollback()
        self.assertEqual(self.backend.observe(), observed)
        self.assertEqual(len(self.backend.calls), 1)

    def test_effect_before_durable_ack_is_unknown_not_reexecuted(self):
        self.start()
        def fail(point):
            if point == "operation.0.after_effect":
                raise Crash(point)
        with self.assertRaises(Crash):
            participant.apply(self.tx, backend=self.backend, failpoint=fail)
        with self.assertRaisesRegex(scheduler.SchedulerError, "unknown"):
            participant.apply(self.tx, backend=self.backend)
        with self.assertRaisesRegex(scheduler.SchedulerError, "unknown"):
            self.rollback()
        self.assertEqual(len(self.backend.calls), 1)

    def test_before_effect_crash_can_be_observed_restored_without_writes(self):
        self.start()
        def fail(point):
            if point == "operation.0.before_effect":
                raise Crash(point)
        with self.assertRaises(Crash):
            participant.apply(self.tx, backend=self.backend, failpoint=fail)
        with self.assertRaisesRegex(scheduler.SchedulerError, "unknown"):
            participant.apply(self.tx, backend=self.backend)
        self.assertEqual(self.rollback()["status"], "tasks_restored")
        self.assertEqual(self.backend.calls, [])

    def test_ack_before_readback_crash_is_resumed_without_duplicate_effect(self):
        self.start()
        def fail(point):
            if point == "operation.0.after_ack":
                raise Crash(point)
        with self.assertRaises(Crash):
            participant.apply(self.tx, backend=self.backend, failpoint=fail)
        participant.apply(journal.load_active_transaction(self.root / "recovery"), backend=self.backend)
        self.assertEqual(len(self.backend.calls), 4)
        self.assertEqual(self.backend.observe(), self.after)

    def test_confirmed_no_mutation_rejection_allows_partial_rollback(self):
        self.start()
        self.backend.reject_at = 1
        with self.assertRaises(participant.NoMutation):
            participant.apply(self.tx, backend=self.backend)
        self.backend.reject_at = None
        self.rollback()
        self.assertEqual(len(self.backend.calls), 2)
        self.assertEqual(self.backend.observe(), self.before)

    def test_ack_is_not_independent_effect_readback(self):
        self.start()
        def drift(backend):
            backend.rows[0] = task(backend.rows[0]["name"], enabled=False, state="Disabled", argument="foreign")
        self.backend.after_write = drift
        with self.assertRaisesRegex(scheduler.SchedulerError, "changed"):
            participant.apply(self.tx, backend=self.backend)
        with self.assertRaises(scheduler.SchedulerError):
            self.rollback()
        self.assertEqual(len(self.backend.calls), 1)

    def test_rollback_conflict_preserves_user_task(self):
        self.start()
        participant.apply(self.tx, backend=self.backend)
        self.backend.rows[0] = task(enabled=False, state="Disabled", argument="foreign")
        observed = self.backend.observe()
        with self.assertRaises(scheduler.SchedulerError):
            self.rollback()
        self.assertEqual(self.backend.observe(), observed)
        self.assertEqual(len(self.backend.calls), 4)

    def test_recovered_rollback_never_repeats_an_effect_with_lost_ack(self):
        self.start()
        participant.apply(self.tx, backend=self.backend)
        self.tx.append("rollback_started")
        def fail(point):
            if point == "restore.3.after_effect":
                raise Crash(point)
        with self.assertRaises(Crash):
            participant.restore(self.tx, backend=self.backend, failpoint=fail)
        participant.restore(self.tx, backend=self.backend)
        self.assertEqual(len(self.backend.calls), 8)
        self.assertEqual(self.backend.observe(), self.before)

    def test_terminal_rollback_is_readonly_even_after_user_drift(self):
        self.start()
        participant.apply(self.tx, backend=self.backend)
        self.rollback()
        self.backend.rows[0] = task(enabled=False, state="Disabled", argument="later user edit")
        with self.assertRaises(scheduler.SchedulerError):
            participant.restore(self.tx, backend=self.backend)
        self.assertEqual(len(self.backend.calls), 8)

    def test_tampered_receipt_cannot_authorize_rollback(self):
        self.start()
        participant.apply(self.tx, backend=self.backend)
        receipt = self.tx.transaction_root / participant.STORE_NAME / "0000-ack.json"
        raw = receipt.read_bytes()
        receipt.write_bytes(raw.replace(b'"operation_sha256":', b'"foreign_sha256":'))
        with self.assertRaises(scheduler.SchedulerError):
            self.rollback()
        self.assertEqual(len(self.backend.calls), 4)

    def test_active_task_or_unknown_inventory_never_gets_stopped(self):
        self.start()
        self.backend.rows[0]["state"] = "Running"
        with self.assertRaises(scheduler.SchedulerError):
            participant.apply(self.tx, backend=self.backend)
        self.assertEqual(self.backend.calls, [])

    def test_every_forward_crash_boundary_preserves_ownership_rules(self):
        for index in range(4):
            for boundary in ("before_effect", "after_effect", "after_ack", "after_verified"):
                with self.subTest(index=index, boundary=boundary):
                    self.setUp()
                    self.start()
                    target = f"operation.{index}.{boundary}"
                    def fail(point):
                        if point == target:
                            raise Crash(point)
                    with self.assertRaises(Crash):
                        participant.apply(self.tx, backend=self.backend, failpoint=fail)
                    calls = len(self.backend.calls)
                    if boundary in {"after_ack", "after_verified"}:
                        participant.apply(self.tx, backend=self.backend)
                        self.assertEqual(len(self.backend.calls), 4)
                        self.rollback()
                        self.assertEqual(len(self.backend.calls), 8)
                    else:
                        with self.assertRaisesRegex(scheduler.SchedulerError, "unknown"):
                            participant.apply(self.tx, backend=self.backend)
                        if index == 0 and boundary == "before_effect":
                            self.rollback()
                        else:
                            with self.assertRaisesRegex(scheduler.SchedulerError, "unknown"):
                                self.rollback()
                        self.assertEqual(len(self.backend.calls), calls)

    def test_every_rollback_crash_boundary_avoids_duplicate_effects(self):
        for index in range(4):
            for boundary in ("before_effect", "after_effect", "after_ack", "after_verified"):
                with self.subTest(index=index, boundary=boundary):
                    self.setUp()
                    self.start()
                    participant.apply(self.tx, backend=self.backend)
                    self.tx.append("rollback_started")
                    target = f"restore.{index}.{boundary}"
                    def fail(point):
                        if point == target:
                            raise Crash(point)
                    with self.assertRaises(Crash):
                        participant.restore(self.tx, backend=self.backend, failpoint=fail)
                    calls = len(self.backend.calls)
                    if boundary == "before_effect":
                        with self.assertRaises(scheduler.SchedulerError):
                            participant.restore(self.tx, backend=self.backend)
                        self.assertEqual(len(self.backend.calls), calls)
                    else:
                        participant.restore(self.tx, backend=self.backend)
                        self.assertEqual(len(self.backend.calls), 8)
                        self.assertEqual(self.backend.observe(), self.before)

    def test_concurrent_consumer_cannot_duplicate_effects(self):
        self.start()
        entered, release = threading.Event(), threading.Event()
        def pause(_backend):
            entered.set()
            if not release.wait(10):
                raise RuntimeError("fixture timed out waiting for second consumer")
        self.backend.after_write = pause
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(participant.apply, self.tx, backend=self.backend)
            try:
                self.assertTrue(entered.wait(10))
                with self.assertRaises(scheduler.SchedulerError):
                    participant.apply(self.tx, backend=self.backend)
                self.assertEqual(len(self.backend.calls), 1)
            finally:
                release.set()
            self.assertEqual(future.result()["status"], "tasks_verified")
        self.assertEqual(len(self.backend.calls), 4)

    def test_python_equality_object_is_not_a_native_ack(self):
        class MagicAck:
            def __ne__(self, _other):
                return False
        self.start()
        original = self.backend.replace
        def replace(**kwargs):
            original(**kwargs)
            return MagicAck()
        self.backend.replace = replace
        with self.assertRaisesRegex(scheduler.SchedulerError, "acknowledgement"):
            participant.apply(self.tx, backend=self.backend)
        self.assertEqual(len(self.backend.calls), 1)

    def test_parent_phase_drift_after_last_effect_cannot_report_success(self):
        self.start()
        def drift(backend):
            if len(backend.calls) == 4:
                self.tx.append("rollback_started")
        self.backend.after_write = drift
        with self.assertRaisesRegex(scheduler.SchedulerError, "phase"):
            participant.apply(self.tx, backend=self.backend)
        self.assertFalse((self.tx.transaction_root / participant.STORE_NAME / "applied.json").exists())

    def test_in_memory_plan_changes_cannot_override_the_sealed_parent(self):
        self.start()
        self.tx.descriptor["expected_postconditions"]["windows_scheduler"]["new_task_activation_authority"] = True
        with self.assertRaisesRegex(scheduler.SchedulerError, "active"):
            participant.apply(self.tx, backend=self.backend)
        self.assertEqual(self.backend.calls, [])

    def test_unknown_recovery_file_is_retained_and_blocks_further_effects(self):
        self.start()
        participant.apply(self.tx, backend=self.backend)
        unexpected = self.tx.transaction_root / participant.STORE_NAME / ".interrupted-publish"
        unexpected.write_bytes(b"retained incomplete evidence")
        with self.assertRaisesRegex(scheduler.SchedulerError, "receipt"):
            self.rollback()
        self.assertEqual(unexpected.read_bytes(), b"retained incomplete evidence")
        self.assertEqual(len(self.backend.calls), 4)

    def test_existing_enabled_task_preserved_but_new_task_not_activated(self):
        before = scheduler.snapshot([task()])
        after = scheduler.snapshot([task(argument="updated")] + [
            task(name, enabled=False, state="Disabled", argument="new")
            for name in scheduler.DESIRED_LABELS if name != "Sulde-Codex-Harvest"
        ])
        plan = participant.prepare(before, after, generation=GENERATION)
        self.assertEqual(plan["after"]["disabled_labels"], ["Sulde-Daily-Distill", "Sulde-Memory-Embed"])
        self.assertFalse(plan["new_task_activation_authority"])


if __name__ == "__main__":
    unittest.main()
