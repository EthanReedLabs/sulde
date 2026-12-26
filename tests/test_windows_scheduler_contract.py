"""Task Scheduler readback and reversible plans, without changing real tasks."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/release"))
import windows_scheduler as scheduler


def task(name="Sulde-Codex-Harvest", *, enabled=True, state="Ready", argument="old generation"):
    xml = ('<Task xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task"><Settings>'
           f'<Enabled>{str(enabled).lower()}</Enabled></Settings><Actions><Exec>'
           f'<Command>pythonw.exe</Command><Arguments>{argument}</Arguments>'
           '<WorkingDirectory>C' ':\\fixture</WorkingDirectory></Exec></Actions></Task>')
    return {"name": name, "path": "\\", "enabled": enabled, "state": state, "xml": xml}


class WindowsSchedulerContractTests(unittest.TestCase):
    def test_native_readback_snapshot_is_stable_and_tracks_disabled_tasks(self):
        snapshot = scheduler.snapshot([task(enabled=False, state="Disabled"), task("Sulde-Daily-Distill")])
        self.assertEqual(snapshot["disabled_labels"], ["Sulde-Codex-Harvest"])
        reversed_snapshot = scheduler.snapshot(list(reversed(snapshot["tasks"])))
        self.assertEqual(snapshot["snapshot_sha256"], reversed_snapshot["snapshot_sha256"])
        self.assertEqual(scheduler.DESIRED_LABELS,
                         ("Sulde-Codex-Harvest", "Sulde-Daily-Distill", "Sulde-Memory-Embed"))

    def test_unknown_nested_duplicate_or_malformed_inventory_is_rejected(self):
        bad = ([task("Sulde-Unknown")], [dict(task(), path="\\foreign\\")], [task(), task()],
               [dict(task(), enabled="false")], [dict(task(), xml="<!DOCTYPE Task><Task/>")],
               [dict(task(), xml="<Task/>")], [dict(task(), enabled=False)])
        for rows in bad:
            with self.subTest(rows=rows), self.assertRaises(scheduler.SchedulerError):
                scheduler.snapshot(rows)

    def test_running_or_queued_task_blocks_plan_without_termination(self):
        for state in ("Running", "Queued"):
            with self.subTest(state=state), self.assertRaisesRegex(scheduler.SchedulerError, "active"):
                scheduler.reconciliation_plan(scheduler.snapshot([task(state=state)]))

    def test_new_tasks_default_disabled_and_existing_disabled_state_is_preserved(self):
        plan = scheduler.reconciliation_plan(scheduler.snapshot([task(), task("Sulde-Daily-Distill", enabled=False)]))
        self.assertEqual(plan["enabled_labels"], ["Sulde-Codex-Harvest"])
        self.assertEqual(plan["disabled_labels"], ["Sulde-Daily-Distill", "Sulde-Memory-Embed"])
        self.assertFalse(plan["termination_authority"])
        self.assertFalse(plan["new_task_activation_authority"])

    def test_historical_status_task_is_retired_but_unknown_tasks_are_not(self):
        plan = scheduler.reconciliation_plan(scheduler.snapshot([task("Sulde-Status-Refresh")]))
        self.assertEqual(plan["retire_labels"], ["Sulde-Status-Refresh"])

    def test_cas_detects_action_and_enabled_state_changes(self):
        before = scheduler.snapshot([task()])
        for rows in ([task(argument="foreign generation")], [task(enabled=False)], []):
            with self.assertRaisesRegex(scheduler.SchedulerError, "changed"):
                scheduler.verify_prestate(before, scheduler.snapshot(rows))
        scheduler.verify_prestate(before, scheduler.snapshot([task()]))

    def test_modified_snapshot_digest_is_rejected(self):
        damaged = scheduler.snapshot([task()])
        damaged["tasks"][0]["xml"] = task(argument="tampered")["xml"]
        with self.assertRaisesRegex(scheduler.SchedulerError, "digest"):
            scheduler.reconciliation_plan(damaged)

    def test_inventory_runner_is_readonly_and_rejects_nonzero_or_bad_json(self):
        calls = []
        def runner(argv, **kwargs):
            calls.append(argv)
            return type("Result", (), {"returncode": 0, "stdout": json.dumps([task()]), "stderr": ""})()
        result = scheduler.read_inventory(runner)
        self.assertEqual(result["tasks"][0]["name"], "Sulde-Codex-Harvest")
        command = calls[0][-1]
        self.assertIn("Export-ScheduledTask", command)
        for forbidden in ("Register-ScheduledTask", "Unregister-ScheduledTask", "Disable-ScheduledTask", "Stop-ScheduledTask"):
            self.assertNotIn(forbidden, command)
        for code, stdout in ((1, "[]"), (0, "{}"), (0, "not-json")):
            def failed(*args, **kwargs):
                return type("Result", (), {"returncode": code, "stdout": stdout, "stderr": "fixture failure"})()
            with self.assertRaises(scheduler.SchedulerError):
                scheduler.read_inventory(failed)


if __name__ == "__main__":
    unittest.main()
