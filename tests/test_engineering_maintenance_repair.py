"""Real producer controls and external-boundary fault injections for D07."""
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import sys
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/kb"))
import experience_maintenance as maintenance
import task_context
from engineering_contract import EvaluationBudget, task_binding
from requirement_evidence import workspace_key

spec = importlib.util.spec_from_file_location("repair_retention", ROOT / "scripts/kb/derived-details.py")
retention = importlib.util.module_from_spec(spec)
spec.loader.exec_module(retention)


class RepairTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.project = self.base / "project"
        self.project.mkdir()
        self.source = self.project / "value.py"
        self.source.write_text("VALUE = 1\n", encoding="utf-8")
        self.env = patch.dict(os.environ, {"SULDE_HOME": str(self.base / "sulde")})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.binding = task_binding(project_key="repair", workspace_key=workspace_key(self.project),
            task_id="repair", task_version="1", definition_sha256="a" * 64,
            caller_instance="test", adapter="test")
        self.created = time.time()
        self.now = self.created + 40 * 86400
        self.first = self.refresh(self.created)
        base, relative = task_context.cache_location(self.project, self.binding)
        self.store = base / relative
        self.second = self.refresh(self.created + 1)
        self.home = self.base / "schedule"

    def refresh(self, stamp):
        with patch.object(task_context.time, "time", return_value=stamp):
            result = task_context.refresh(self.project, {"binding": self.binding, "paths": ["value.py"]},
                                          EvaluationBudget(time.monotonic() + 5))
        self.assertTrue(result["persisted"], result)
        return result

    def old_meta(self, **changes):
        path = self.store / (self.first["object_sha256"] + ".meta.json")
        value = json.loads(path.read_text(encoding="utf-8"))
        value.update(changes)
        path.write_text(json.dumps(value), encoding="utf-8")

    def plan(self):
        return retention.engineering_plan(self.store, at=self.now)

    def tick(self, offset, stores=None, **kwargs):
        return maintenance.engineering_maintenance(self.home, stores or [self.store],
            now=datetime.fromtimestamp(self.now + offset, timezone.utc).isoformat(),
            persist_schedule=True, **kwargs)

    def test_real_producer_normal_control(self):
        plan = self.plan()
        self.assertEqual([row["sha256"] for row in plan["candidates"]], [self.first["object_sha256"]])
        self.assertEqual(plan["protected"], 1)

    def test_invalid_generator_type_is_not_a_candidate(self):
        self.old_meta(generatorVersion={"unexpected_type": "version"})
        self.assertEqual(self.plan()["candidates"], [])

    def test_source_loss_is_not_reconstructable(self):
        self.source.unlink()
        self.assertEqual(self.plan()["candidates"], [])

    def test_source_drift_before_reclaim_preserves_quarantine(self):
        plan = self.plan()
        retention.engineering_transition(self.store, plan, "quarantine", at=self.now)
        retention.engineering_transition(self.store, plan, "readback", at=self.now)
        self.source.write_text("VALUE = 2\n", encoding="utf-8")
        quarantined = self.store / ".quarantine" / plan["plan_id"]
        before = {p.name: p.read_bytes() for p in quarantined.iterdir()}
        with self.assertRaises(ValueError):
            retention.engineering_transition(self.store, plan, "reclaim", at=self.now + 8 * 86400)
        self.assertEqual(before, {p.name: p.read_bytes() for p in quarantined.iterdir()})

    def test_persistent_failure_stops_after_two_retries(self):
        (self.store / "references.json").write_text("{broken", encoding="utf-8")
        for offset in (0, 3601, 90002):
            self.assertEqual(self.tick(offset)["status"], "degraded")
        planner = maintenance.component("derived-details")
        with patch.dict(planner, {"engineering_plan": lambda *a, **kw: self.fail("exhausted planner executed")}):
            self.assertEqual(self.tick(176403)["status"], "retry_exhausted")

    def test_bad_store_does_not_starve_healthy_store(self):
        broken = self.base / "broken"
        broken.mkdir()
        (broken / "references.json").write_text("{broken", encoding="utf-8")
        self.assertEqual(self.tick(0, [broken, self.store])["status"], "degraded")
        self.assertEqual(self.tick(1, [broken, self.store])["status"], "dry_run")

    def test_legacy_unknown_producer_and_bad_versions_stay_protected(self):
        path = self.store / (self.first["object_sha256"] + ".meta.json")
        original = path.read_bytes()
        variants = [{"sourceVersion": value} for value in ([], {}, None, True, "unknown", "f" * 64)]
        variants += [{"generatorVersion": value} for value in (None, [], "unknown", "f" * 64)]
        variants += [{"artifact_kind": "requirement_rendering"}, {"rebuild": None}]
        for change in variants:
            with self.subTest(change=change):
                path.write_bytes(original)
                self.old_meta(**change)
                self.assertEqual(self.plan()["candidates"], [])
                self.assertEqual(sum(self.plan()["protected_reasons"].values()), 2)
        path.write_bytes(original)
        value = json.loads(original)
        value.pop("rebuild", None)
        path.write_text(json.dumps(value), encoding="utf-8")
        self.assertEqual(self.plan()["candidates"], [])
        self.assertEqual(path.read_text(encoding="utf-8"), json.dumps(value), "no provenance backfill")

    def test_source_drift_before_quarantine_and_restore_after_loss(self):
        plan = self.plan()
        self.source.write_text("VALUE = 2\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            retention.engineering_transition(self.store, plan, "quarantine", at=self.now)
        self.assertFalse((self.store / ".quarantine").exists())
        self.source.write_text("VALUE = 1\n", encoding="utf-8")
        retention.engineering_transition(self.store, plan, "quarantine", at=self.now)
        self.source.unlink()
        with self.assertRaises(ValueError):
            retention.engineering_transition(self.store, plan, "readback", at=self.now)
        self.assertEqual(retention.engineering_transition(self.store, plan, "restore", at=self.now)["status"], "restored")

    def test_reference_arrival_before_reclaim_preserves_detail(self):
        plan = self.plan()
        retention.engineering_transition(self.store, plan, "quarantine", at=self.now)
        retention.engineering_transition(self.store, plan, "readback", at=self.now)
        ref = self.store / "references.json"
        value = json.loads(ref.read_text(encoding="utf-8"))
        value["sha256s"].append(self.first["object_sha256"])
        ref.write_text(json.dumps(value), encoding="utf-8")
        with self.assertRaises(ValueError):
            retention.engineering_transition(self.store, plan, "reclaim", at=self.now + 8 * 86400)
        self.assertTrue((self.store / ".quarantine" / plan["plan_id"] / plan["candidates"][0]["file"]).exists())

    def exhaust(self):
        references = self.store / "references.json"
        good = references.read_bytes()
        references.write_text("{broken", encoding="utf-8")
        for offset in (0, 3601, 90002):
            self.assertEqual(self.tick(offset)["status"], "degraded")
        return references, good

    def test_reference_repair_resets_only_its_bounded_budget(self):
        references, good = self.exhaust()
        self.assertEqual(self.tick(176403)["status"], "retry_exhausted")
        references.write_bytes(good)
        self.assertEqual(self.tick(176404)["status"], "dry_run")
        self.assertEqual(self.tick(176405)["status"], "not_due")

    def test_explicit_request_id_cannot_be_replayed_to_reset_again(self):
        self.exhaust()
        self.assertEqual(self.tick(176403, retry_request="repair-A")["attempts_failed"], 1)
        self.assertEqual(self.tick(176404, retry_request="repair-A")["status"], "not_due")
        self.assertEqual(self.tick(176405, retry_request="repair-B")["attempts_failed"], 1)
        self.assertEqual(self.tick(176406, retry_request="repair-A")["status"], "not_due")

    def test_unknown_input_observation_does_not_reopen_exhausted_planner(self):
        self.exhaust()
        with patch.object(maintenance, "_engineering_input", return_value=None):
            self.assertEqual(self.tick(176403)["status"], "retry_exhausted")

    def test_legacy_v1_migration_preserves_cursor_and_exhaustion(self):
        path = self.home / "life/engineering-maintenance.json"
        path.parent.mkdir(parents=True)
        cursor = {"inventory_sha256": "a" * 64, "offset": 250}
        old = {"schema": "sulde-engineering-maintenance-v1", "offset": 0, "weekly_at": 0,
               "inventory": maintenance.digest([str(self.store)]), "failures": 2,
               "cursor": cursor, "next_at": self.now + 86400}
        path.write_text(json.dumps(old), encoding="utf-8")
        self.assertEqual(self.tick(176403)["status"], "retry_exhausted")
        migrated = json.loads(path.read_text(encoding="utf-8"))
        slot = migrated["stores"][maintenance.digest(str(self.store))]
        self.assertEqual(slot["cursor"], cursor)
        self.assertEqual(slot["failures"], 3)
        self.assertEqual(migrated["migrated_from_sha256"], maintenance.digest(old))

    def test_corrupt_schedule_is_reported_without_replacing_bytes(self):
        path = self.home / "life/engineering-maintenance.json"
        path.parent.mkdir(parents=True)
        path.write_text("{broken", encoding="utf-8")
        self.assertEqual(self.tick(0)["status"], "degraded")
        self.assertEqual(path.read_text(encoding="utf-8"), "{broken")

    def test_legacy_wrong_type_is_not_migrated_into_valid_state(self):
        path = self.home / "life/engineering-maintenance.json"
        path.parent.mkdir(parents=True)
        value = {"schema": "sulde-engineering-maintenance-v1", "offset": 0, "weekly_at": 0,
                 "inventory": maintenance.digest([str(self.store)]), "failures": 2.0, "cursor": None, "next_at": 0}
        path.write_text(json.dumps(value), encoding="utf-8")
        before = path.read_bytes()
        self.assertEqual(self.tick(0)["status"], "degraded")
        self.assertEqual(before, path.read_bytes())

    def test_readonly_schedule_does_not_create_state(self):
        value = maintenance.engineering_maintenance(self.home, [self.store], persist_schedule=False)
        self.assertEqual(value["status"], "dry_run")
        self.assertFalse(self.home.exists())

    def test_result_persistence_failure_does_not_erase_attempt_reservation(self):
        (self.store / "references.json").write_text("{broken", encoding="utf-8")
        original = maintenance.write_object
        for offset in (0, 3601, 90002):
            calls = []
            def fail_result(path, value, **kwargs):
                calls.append(path)
                if len(calls) == 2:
                    raise OSError("injected result persistence failure")
                return original(path, value, **kwargs)
            with patch.object(maintenance, "write_object", side_effect=fail_result):
                self.assertEqual(self.tick(offset)["status"], "degraded")
            self.assertEqual(len(calls), 2)
        self.assertEqual(self.tick(176403)["status"], "retry_exhausted")

    def test_schedule_lock_contention_never_dispatches_an_extra_attempt(self):
        from file_lock import lock_exclusive_nonblocking, unlock
        directory = self.home / "life"
        directory.mkdir(parents=True)
        with (directory / ".engineering-maintenance.lock").open("w+b") as stream:
            lock_exclusive_nonblocking(stream)
            try:
                self.assertEqual(self.tick(0)["status"], "degraded")
                self.assertFalse((directory / "engineering-maintenance.json").exists())
            finally:
                unlock(stream)
        self.assertEqual(self.tick(1)["status"], "dry_run")

    def test_old_plan_restoration_does_not_require_new_recipe(self):
        plan = self.plan()
        retention.engineering_transition(self.store, plan, "quarantine", at=self.now)
        legacy = json.loads(json.dumps(plan))
        for row in legacy["candidates"]:
            row.pop("rebuild")
        legacy.pop("protected_reasons", None)
        legacy["plan_id"] = retention.digest({k: v for k, v in legacy.items() if k != "plan_id"})
        area = self.store / ".quarantine"
        (area / plan["plan_id"]).rename(area / legacy["plan_id"])
        transaction = area / legacy["plan_id"] / "transaction.json"
        value = json.loads(transaction.read_text(encoding="utf-8"))
        value["plan_id"] = legacy["plan_id"]
        transaction.write_text(json.dumps(value), encoding="utf-8")
        self.source.unlink()
        with self.assertRaises(ValueError):
            retention.engineering_transition(self.store, legacy, "reclaim", at=self.now + 8 * 86400)
        self.assertEqual(retention.engineering_transition(self.store, legacy, "restore", at=self.now)["status"], "restored")

    def test_readonly_retry_request_cannot_dispatch_exhausted_work(self):
        self.exhaust()
        state = self.home / "life/engineering-maintenance.json"
        before = state.read_bytes()
        planner = maintenance.component("derived-details")
        calls = []
        original = planner["engineering_plan"]
        def observed(*args, **kwargs):
            calls.append(True)
            return original(*args, **kwargs)
        with patch.dict(planner, {"engineering_plan": observed}):
            for _ in range(4):
                value = maintenance.engineering_maintenance(self.home, [self.store], persist_schedule=False,
                    now=datetime.fromtimestamp(self.now + 176403, timezone.utc).isoformat(), retry_request="read-preview")
                self.assertEqual(value["status"], "retry_exhausted")
        self.assertEqual(calls, [])
        self.assertEqual(before, state.read_bytes())

    def test_identical_atomic_reference_rewrite_is_not_a_repair(self):
        references, _ = self.exhaust()
        before = maintenance._engineering_input(self.store)
        pending = self.store / "references.pending"
        pending.write_bytes(references.read_bytes())
        os.replace(pending, references)
        self.assertEqual(maintenance._engineering_input(self.store), before)
        self.assertEqual(self.tick(176403)["status"], "retry_exhausted")

    def test_corrupt_v2_input_or_request_history_preserves_state(self):
        self.exhaust()
        state = self.home / "life/engineering-maintenance.json"
        original = state.read_bytes()
        for change in ({"input": False}, {"input": "broken"}, {"retry_requests": ["bad-hash"]},
                       {"retry_requests": ["a" * 64, "a" * 64]}):
            with self.subTest(change=change):
                value = json.loads(original)
                value["stores"][maintenance.digest(str(self.store))].update(change)
                state.write_text(json.dumps(value), encoding="utf-8")
                before = state.read_bytes()
                self.assertEqual(self.tick(176403, retry_request="new-request")["status"], "degraded")
                self.assertEqual(state.read_bytes(), before)


class MaintenanceEntryTests(unittest.TestCase):
    setUp = RepairTests.setUp
    refresh = RepairTests.refresh
    def test_real_life_cli_records_maintenance_without_deletion(self):
        self.refresh(time.time() - 40 * 86400)
        self.refresh(time.time())
        env = {**os.environ, "SULDE_KB_HOME": str(self.home), "PYTHONDONTWRITEBYTECODE": "1",
               "SULDE_RUNTIME_ROOT": str(ROOT), "SULDE_TEST_MODE": "1"}
        env.pop("SULDE_SCHEDULER_ACTIVATION_ID", None)
        for bad in (False, True):
            if bad:
                (self.store / "references.json").write_text("{broken", encoding="utf-8")
            result = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/kb/life-cycle.py"), "--run",
                "--engineering-derived-store", str(self.store), "--engineering-retry-request", "entry-" + str(bad)],
                env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
            self.assertIn(result.returncode, (0, 1), result.stderr)
            # Empty isolated home cannot claim production scheduler ready. The
            # actual persisted maintenance projection is the acceptance target.
            state = json.loads((self.home / "life/state.json").read_text(encoding="utf-8"))
            observed = state["engineering_retention"]
            self.assertEqual(observed["status"], "degraded" if bad else "dry_run", result.stderr)
            self.assertFalse(observed["deletion_performed"])
            if not bad:
                self.assertGreater(observed["candidates"], 0)
        self.assertFalse((self.store / ".quarantine").exists())
