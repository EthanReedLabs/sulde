"""Opt-in registration and actual-producer controls; no production state."""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/kb"))
import engineering_maintenance_policy as policy
import experience_maintenance as maintenance
import task_context
from engineering_contract import EvaluationBudget, task_binding
from requirement_evidence import workspace_key


class PolicyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.project = self.base / "project"
        self.project.mkdir()
        subprocess.run(["git", "init", "-q", str(self.project)], check=True, capture_output=True)
        (self.project / "value.py").write_text("VALUE = 1\n", encoding="utf-8")
        self.product = self.base / "product"
        self.home = self.product / "data/kb"
        env = patch.dict(os.environ, {"SULDE_HOME": str(self.product), "SULDE_KB_HOME": str(self.home),
                                     "PYTHONDONTWRITEBYTECODE": "1"})
        env.start()
        self.addCleanup(env.stop)
        self.created = time.time() - 40 * 86400
        self.now = datetime.now(timezone.utc).isoformat()
        self.binding = task_binding(project_key=workspace_key(self.project / ".git"),
            workspace_key=workspace_key(self.project), task_id="policy", task_version="1",
            definition_sha256="a" * 64, caller_instance="test", adapter="test")
        self.policy_path = self.home / "life" / policy.NAME

    def produce(self, project=None, binding=None):
        project, binding = project or self.project, binding or self.binding
        objects = []
        for stamp in (self.created, self.created + 1):
            with patch.object(task_context.time, "time", return_value=stamp):
                result = task_context.refresh(project, {"binding": binding, "paths": ["value.py"]},
                                              EvaluationBudget(time.monotonic() + 5))
            self.assertTrue(result["persisted"], result)
            objects.append(result["object_sha256"])
        base, relative = task_context.cache_location(project, binding)
        return base / relative, objects

    def snapshot(self, root):
        return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}

    def enable(self):
        result = policy.configure(self.home, self.project)
        self.assertEqual(result["status"], "enabled")
        return result

    def tick(self):
        return policy.observe(self.home, persist_schedule=True, now=self.now)

    def test_normal_real_producer_plan_and_due_state(self):
        store, _ = self.produce()
        self.enable()
        before = self.snapshot(store)
        result = self.tick()
        self.assertEqual(result["status"], "dry_run", result)
        self.assertEqual((result["stores"], result["candidates"], result["protected"]), (1, 1, 1))
        self.assertFalse(result["deletion_performed"])
        self.assertEqual(self.tick()["status"], "not_due")
        self.assertEqual(before, self.snapshot(store))
        self.assertFalse((store / ".quarantine").exists())

    def test_absent_disabled_and_empty_do_not_plan_or_create_cache(self):
        self.assertEqual(self.tick()["status"], "not_configured")
        self.assertFalse(self.product.exists())
        self.enable()
        before = self.snapshot(self.product)
        with patch.object(maintenance, "component", side_effect=AssertionError("empty planner invoked")):
            result = self.tick()
        self.assertEqual(result["status"], "waiting_for_data")
        self.assertFalse(result["planner_called"])
        self.assertEqual(before, self.snapshot(self.product))
        self.assertFalse((self.product / "cache").exists())
        policy.configure(self.home, enabled=False)
        before = self.snapshot(self.product)
        self.assertEqual(self.tick()["status"], "disabled")
        self.assertEqual(before, self.snapshot(self.product))

    def test_reenable_keeps_existing_store_failure_budget(self):
        store, _ = self.produce()
        self.enable()
        (store / "current.json").write_text("{broken", encoding="utf-8")
        self.assertEqual(self.tick()["status"], "degraded")
        before = (self.home / "life/engineering-maintenance.json").read_bytes()
        policy.configure(self.home, enabled=False)
        self.enable()
        self.assertEqual(self.tick()["status"], "not_due")
        self.assertEqual(before, (self.home / "life/engineering-maintenance.json").read_bytes())

    def two_stores(self):
        first, _ = self.produce()
        sibling = self.project / ".worktrees/other"
        sibling.mkdir(parents=True)
        (sibling / "value.py").write_text("VALUE = 1\n", encoding="utf-8")
        second, _ = self.produce(sibling, {**self.binding, "workspace_key": workspace_key(sibling)})
        return sorted((first, second))

    def assert_pointer_failure_is_local(self, fault):
        bad, good = self.two_stores()
        pointer = bad / "current.json"
        if fault == "fifo":
            pointer.unlink()
            os.mkfifo(pointer)
        else:
            pointer.write_bytes(fault)
        self.enable()
        before = self.snapshot(good)
        failed = self.tick()
        self.assertEqual(failed["status"], "degraded")
        self.assertEqual(failed["attempts_failed"], 1)
        self.assertIn("store_id", failed)
        result = self.tick()
        self.assertEqual(result["status"], "dry_run", result)
        self.assertEqual(result["stores"], 2)
        self.assertEqual(before, self.snapshot(good))

    def test_bad_store_does_not_starve_healthy_sibling(self):
        self.assert_pointer_failure_is_local(b"{broken")

    def test_oversized_pointer_keeps_sibling_queue_progress(self):
        self.assert_pointer_failure_is_local(b"x" * 65537)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "requires POSIX FIFO")
    def test_nonregular_pointer_keeps_sibling_queue_progress(self):
        self.assert_pointer_failure_is_local("fifo")

    def test_readonly_status_and_idempotent_enable_keep_schedule(self):
        self.produce()
        self.enable()
        self.tick()
        before = self.snapshot(self.product)
        self.enable()
        result = policy.observe(self.home, now=self.now)
        self.assertEqual(result["status"], "not_due")
        self.assertFalse(result["schedule_persisted"])
        self.assertEqual(before, self.snapshot(self.product))

    def test_scope_change_is_rejected_without_replacing_policy(self):
        self.enable()
        other = self.base / "another"
        subprocess.run(["git", "init", "-q", str(other)], check=True, capture_output=True)
        before = self.policy_path.read_bytes()
        with self.assertRaises(ValueError):
            policy.configure(self.home, other)
        self.assertEqual(before, self.policy_path.read_bytes())

    def test_durable_binding_survives_device_number_change_only(self):
        volume = "12345678-1234-1234-1234-123456789abc"
        with patch.object(policy, "_volume_uuid", return_value=volume):
            self.enable()
            value = policy.load(self.home)
            self.assertEqual(value["schema"], policy.STABLE_SCHEMA)
            # A remount changes st_dev, not the volume UUID or file IDs.
            for name in ("project_identity", "git_identity"):
                value[name][0] += 1
            self.policy_path.write_text(json.dumps(value), encoding="utf-8")
            before = self.snapshot(self.product)
            self.assertEqual(self.tick()["status"], "waiting_for_data")
            self.enable()
            self.assertEqual(before, self.snapshot(self.product))
            with patch.object(policy, "_volume_uuid", return_value="a" + volume[1:]):
                result = self.tick()
                self.assertEqual((result["status"], result["reason"]),
                                 ("degraded", "project_identity_drift"))
                self.assertEqual(result["recovery_action"], "rebind")
            for name in ("project_identity", "git_identity"):
                changed = {**value, name: [value[name][0], value[name][1] + 1]}
                self.policy_path.write_text(json.dumps(changed), encoding="utf-8")
                self.assertEqual(self.tick()["status"], "degraded")

    def test_legacy_drift_requires_explicit_same_scope_rebind(self):
        with patch.object(policy, "_volume_uuid", return_value=None):
            self.enable()
        old = policy.load(self.home)
        old["project_identity"][0] += 1
        self.policy_path.write_text(json.dumps(old), encoding="utf-8")
        with self.assertRaises(ValueError):
            self.enable()
        result = self.tick()
        self.assertEqual(result["reason"], "project_identity_drift")
        before = self.snapshot(self.product)
        volume = "12345678-1234-1234-1234-123456789abc"
        with patch.object(policy, "_volume_uuid", return_value=volume):
            plan = policy.rebind(self.home, self.project)
            self.assertEqual(before, self.snapshot(self.product))
            applied = policy.rebind(self.home, self.project, apply=True,
                expected_policy_sha256=plan["expected_policy_sha256"],
                expected_candidate_sha256=plan["policy_sha256"])
            self.assertEqual(applied["status"], "rebound")
            backup = self.policy_path.with_name(policy.NAME + "." + plan["expected_policy_sha256"] + ".previous.json")
            self.assertEqual(json.loads(backup.read_bytes()), old)
            self.assertEqual(policy.load(self.home)["schema"], policy.STABLE_SCHEMA)
            self.assertEqual(self.tick()["status"], "waiting_for_data")
            plan = policy.rebind(self.home, self.project)
            self.assertEqual(policy.rebind(self.home, self.project, apply=True,
                expected_policy_sha256=plan["expected_policy_sha256"],
                expected_candidate_sha256=plan["policy_sha256"])["status"], "rebound")
        self.assertFalse((self.product / "cache").exists())

    def test_rebind_cas_scope_race_and_disabled_state(self):
        self.enable()
        policy.configure(self.home, enabled=False)
        plan = policy.rebind(self.home, self.project)
        before = self.snapshot(self.product)
        for old_sha, new_sha in (("0" * 64, plan["policy_sha256"]),
                                 (plan["expected_policy_sha256"], "0" * 64)):
            with self.assertRaisesRegex(ValueError, "CAS"):
                policy.rebind(self.home, self.project, apply=True,
                    expected_policy_sha256=old_sha, expected_candidate_sha256=new_sha)
        with self.assertRaises(ValueError):
            policy.rebind(self.home, self.base / "other")
        original = policy.guard
        @contextmanager
        def replaced_before_lock(home):
            value = json.loads(self.policy_path.read_bytes())
            self.policy_path.write_text(json.dumps({**value, "enabled": True}), encoding="utf-8")
            with original(home) as parent:
                yield parent
        with patch.object(policy, "guard", replaced_before_lock), self.assertRaises(ValueError):
            policy.rebind(self.home, self.project, apply=True,
                expected_policy_sha256=plan["expected_policy_sha256"],
                expected_candidate_sha256=plan["policy_sha256"])
        self.assertFalse(list(self.policy_path.parent.glob("*.previous.json")))
        self.policy_path.write_bytes(before["data/kb/life/" + policy.NAME])
        policy.rebind(self.home, self.project, apply=True,
            expected_policy_sha256=plan["expected_policy_sha256"],
            expected_candidate_sha256=plan["policy_sha256"])
        self.assertEqual(self.tick()["status"], "disabled")

    def test_invalid_durable_identity_is_preserved_as_degraded(self):
        with patch.object(policy, "_volume_uuid", return_value="12345678-1234-1234-1234-123456789abc"):
            self.enable()
        value = policy.load(self.home)
        for volume in (None, "", "0" * 36, "00000000-0000-0000-0000-000000000000"):
            self.policy_path.write_text(json.dumps({**value, "git_volume_uuid": volume}), encoding="utf-8")
            before = self.snapshot(self.product)
            self.assertEqual(self.tick()["status"], "degraded")
            self.assertEqual(before, self.snapshot(self.product))

    def test_project_replaced_at_publication_is_not_reported_rebound(self):
        with patch.object(policy, "_volume_uuid", return_value=None):
            self.enable()
        old = policy.load(self.home)
        old["project_identity"][0] += 1
        self.policy_path.write_text(json.dumps(old), encoding="utf-8")
        plan = policy.rebind(self.home, self.project)
        write = policy.write_object
        def replace_project(path, value, **kwargs):
            if path == self.policy_path:
                self.project.rename(self.base / "previous-project")
                subprocess.run(["git", "init", "-q", str(self.project)], check=True, capture_output=True)
            return write(path, value, **kwargs)
        with patch.object(policy, "write_object", side_effect=replace_project):
            with self.assertRaisesRegex(ValueError, "identity drift"):
                policy.rebind(self.home, self.project, apply=True,
                    expected_policy_sha256=plan["expected_policy_sha256"],
                    expected_candidate_sha256=plan["policy_sha256"])
        backup = self.policy_path.with_name(policy.NAME + "." + plan["expected_policy_sha256"] + ".previous.json")
        self.assertEqual(json.loads(backup.read_bytes()), old)
        self.assertEqual(self.tick()["reason"], "project_identity_drift")
        self.assertFalse((self.product / "cache").exists())

    def test_foreign_namespace_is_not_discovered(self):
        _, _ = self.produce(binding={**self.binding, "project_key": "another-project"})
        self.enable()
        before = self.snapshot(self.product)
        self.assertEqual(self.tick()["status"], "waiting_for_data")
        self.assertEqual(before, self.snapshot(self.product))

    def test_foreign_recipe_is_protected_before_source_rebuild(self):
        store, objects = self.produce()
        self.enable()
        meta = store / (objects[0] + ".meta.json")
        value = json.loads(meta.read_text(encoding="utf-8"))
        value["rebuild"]["root"] = str(self.base / "private-other-project")
        meta.write_text(json.dumps(value), encoding="utf-8")
        before = self.snapshot(store)
        result = self.tick()
        self.assertEqual(result["status"], "dry_run", result)
        self.assertEqual((result["candidates"], result["protected"]), (0, 2))
        self.assertEqual(before, self.snapshot(store))

    def test_corrupt_policy_and_identity_drift_preserve_bytes(self):
        self.produce()
        self.enable()
        original = self.policy_path.read_bytes()
        for variant in (b"{broken", json.dumps({**json.loads(original), "mode": "delete"}).encode("utf-8"),
                        json.dumps({**json.loads(original), "project_identity": [True, 1]}).encode("utf-8"),
                        json.dumps({**json.loads(original), "git_identity": [1, 1]}).encode("utf-8")):
            with self.subTest(variant=variant):
                self.policy_path.write_bytes(variant)
                before = self.snapshot(self.product)
                self.assertEqual(self.tick()["status"], "degraded")
                self.assertEqual(before, self.snapshot(self.product))

    def test_symlink_or_oversized_scope_does_not_plan(self):
        store, _ = self.produce()
        self.enable()
        link = store.parent / ("overlay-" + "c" * 64)
        link.symlink_to(self.base, target_is_directory=True)
        self.assertEqual(self.tick()["status"], "degraded")
        link.unlink()
        for n in range(35):
            (store.parent / ("overlay-" + str(n).zfill(64))).mkdir(exist_ok=True)
        before = self.snapshot(self.product)
        self.assertEqual(self.tick()["status"], "degraded")
        self.assertEqual(before, self.snapshot(self.product))

    def test_half_published_store_does_not_create_schedule(self):
        self.enable()
        _, relative = task_context.cache_location(self.project, self.binding)
        (self.product / "cache" / relative).mkdir(parents=True)
        self.assertEqual(self.tick()["status"], "waiting_for_data")
        self.assertFalse((self.home / "life/engineering-maintenance.json").exists())

    def test_disable_between_discovery_and_lock_cannot_dispatch(self):
        self.produce()
        self.enable()
        original = policy.guard
        @contextmanager
        def disabled_before_acquire(home):
            value = json.loads(self.policy_path.read_text(encoding="utf-8"))
            self.policy_path.write_text(json.dumps({**value, "enabled": False}), encoding="utf-8")
            with original(home) as parent:
                yield parent
        with patch.object(policy, "guard", disabled_before_acquire):
            self.assertEqual(self.tick()["status"], "degraded")
        self.assertFalse((self.home / "life/engineering-maintenance.json").exists())
        self.assertFalse(policy.load(self.home)["enabled"])

    def test_lock_contention_and_write_failure_do_not_change_cache(self):
        store, _ = self.produce()
        self.enable()
        before = self.snapshot(store)
        with policy.guard(self.home):
            self.assertEqual(self.tick()["status"], "degraded")
        with patch.object(maintenance, "write_object", side_effect=OSError("disk unavailable")):
            self.assertEqual(self.tick()["status"], "degraded")
        self.assertEqual(before, self.snapshot(store))
        self.assertFalse((self.home / "life/engineering-maintenance.json").exists())

    def test_registered_worktree_uses_same_scope(self):
        subprocess.run(["git", "-C", str(self.project), "add", "value.py"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.project), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.com",
                        "commit", "-qm", "fixture"], check=True, capture_output=True)
        worktree = self.project / ".worktrees/task"
        subprocess.run(["git", "-C", str(self.project), "worktree", "add", "-b", "fixture", str(worktree)],
                       check=True, capture_output=True)
        store, _ = self.produce(worktree, {**self.binding, "workspace_key": workspace_key(worktree)})
        self.enable()
        self.assertEqual(self.tick()["candidates"], 1)
        self.assertFalse((store / ".quarantine").exists())

    def test_nested_independent_git_is_not_the_registered_project(self):
        nested = self.project / ".worktrees/unrelated"
        nested.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(nested)], check=True, capture_output=True)
        (nested / "value.py").write_text("VALUE = 1\n", encoding="utf-8")
        store, _ = self.produce(nested, {**self.binding, "workspace_key": workspace_key(nested)})
        self.enable()
        before = self.snapshot(store)
        result = self.tick()
        self.assertEqual(result["status"], "dry_run", result)
        self.assertEqual((result["candidates"], result["protected"]), (0, 2))
        self.assertEqual(before, self.snapshot(store))

    def test_git_overrides_cannot_register_or_rebuild_foreign_source(self):
        self.produce()
        self.enable()
        before = self.snapshot(self.product)
        for name in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE"):
            with self.subTest(name=name), patch.dict(os.environ, {name: str(self.project / ".git")}):
                self.assertEqual(self.tick()["status"], "degraded")
                with self.assertRaises(ValueError):
                    policy.configure(self.home, self.project)
                with self.assertRaises(ValueError):
                    policy.source_in_project({"root": str(self.project), "binding": self.binding}, self.project,
                                             EvaluationBudget(time.monotonic() + 1), {})
                self.assertEqual(before, self.snapshot(self.product))
        with patch.dict(os.environ, {"GIT_DIR": str(self.project / ".git")}):
            self.assertEqual(policy.configure(self.home, enabled=False)["status"], "disabled")
            self.assertEqual(self.tick()["status"], "disabled")


class PolicyEntryTests(unittest.TestCase):
    # Entry tests are separately selected after the normal and injection class.
    setUp = PolicyTests.setUp
    produce = PolicyTests.produce

    def cli(self, *args):
        return subprocess.run([sys.executable, "-B", str(ROOT / "scripts/kb/engineering_maintenance_policy.py"), *args],
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15)

    def test_cli_rebind_plan_apply_and_readback_keep_scope_and_original(self):
        with patch.object(policy, "_volume_uuid", return_value=None):
            policy.configure(self.home, self.project)
        value = json.loads(self.policy_path.read_bytes())
        value["project_identity"][0] += 1
        self.policy_path.write_text(json.dumps(value), encoding="utf-8")
        original = self.policy_path.read_bytes()
        self.assertEqual(json.loads(self.cli("status").stdout)["reason"], "project_identity_drift")
        planned = self.cli("rebind", "--project-root", str(self.project))
        self.assertEqual(planned.returncode, 0, planned.stderr)
        plan = json.loads(planned.stdout)
        self.assertEqual(self.policy_path.read_bytes(), original)
        applied = self.cli("rebind", "--project-root", str(self.project), "--apply",
            "--expected-policy-sha256", plan["expected_policy_sha256"],
            "--expected-candidate-sha256", plan["policy_sha256"])
        self.assertEqual(applied.returncode, 0, applied.stderr + applied.stdout)
        self.assertEqual(json.loads(self.cli("status").stdout)["status"], "waiting_for_data")
        backup = list(self.policy_path.parent.glob("*.previous.json"))
        self.assertEqual(len(backup), 1)
        self.assertEqual(json.loads(backup[0].read_bytes()), value)
        if sys.platform == "darwin":
            self.assertEqual(policy.load(self.home)["schema"], policy.STABLE_SCHEMA)
        self.assertFalse((self.product / "cache").exists())

    @unittest.skipUnless(hasattr(os, "mkfifo"), "requires POSIX FIFO")
    def test_fifo_policy_returns_degraded_without_waiting_for_writer(self):
        self.policy_path.parent.mkdir(parents=True)
        os.mkfifo(self.policy_path)
        result = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/kb/engineering_maintenance_policy.py"), "status"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=2)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)["status"], "degraded")
        self.assertFalse((self.product / "cache").exists())

    def test_existing_engineering_entry_cache_is_discovered(self):
        from engineering_entry import _local_binding
        binding = _local_binding(self.project, {"schema": "sulde-local-task-v1", "caller_instance": "test",
            "adapter": "test", "task_version": "1", "definition_sha256": "a" * 64},
            "maintenance-control", EvaluationBudget(time.monotonic() + 5))
        produced = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/kb/engineering_entry.py"),
            "record", "context-refresh", "--root", str(self.project), "--input-json",
            json.dumps({"binding": binding, "paths": ["value.py"]})],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15)
        self.assertEqual(produced.returncode, 0, produced.stderr)
        self.assertTrue(json.loads(produced.stdout)["payload"]["persisted"])
        self.assertEqual(self.cli("enable", "--project-root", str(self.project)).returncode, 0)
        result = json.loads(self.cli("run").stdout)
        self.assertEqual(result["status"], "dry_run", result)
        self.assertEqual((result["stores"], result["candidates"], result["protected"]), (1, 0, 1))

    def test_cli_enable_run_disable_and_life_integration(self):
        self.produce()
        enabled = self.cli("enable", "--project-root", str(self.project))
        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        self.assertEqual(json.loads(enabled.stdout)["status"], "enabled")
        env = {**os.environ, "SULDE_RUNTIME_ROOT": str(ROOT), "SULDE_TEST_MODE": "1"}
        env.pop("SULDE_SCHEDULER_ACTIVATION_ID", None)
        result = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/kb/life-cycle.py"), "--run"],
                                env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        self.assertIn(result.returncode, (0, 1), result.stderr)
        observed = json.loads((self.home / "life/state.json").read_text(encoding="utf-8"))["engineering_retention"]
        self.assertEqual(observed["status"], "dry_run", result.stderr)
        self.assertEqual(observed["candidates"], 1)
        self.assertFalse(observed["deletion_performed"])
        self.assertEqual(json.loads(self.cli("run").stdout)["status"], "not_due")
        self.assertEqual(json.loads(self.cli("disable").stdout)["status"], "disabled")
        self.assertEqual(json.loads(self.cli("status").stdout)["status"], "disabled")


if __name__ == "__main__":
    unittest.main()
