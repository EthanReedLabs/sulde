from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/kb"))
spec = importlib.util.spec_from_file_location("engineering_retention", ROOT / "scripts/kb/derived-details.py")
retention = importlib.util.module_from_spec(spec)
spec.loader.exec_module(retention)
from experience_maintenance import engineering_maintenance
from verification_plan import restricted_reuse_capability
import task_context
from engineering_contract import EvaluationBudget, task_binding
from requirement_evidence import workspace_key


class RetentionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.now = datetime(2026, 10, 10, tzinfo=timezone.utc).timestamp()
        project = self.base / "retention-source"
        project.mkdir()
        (project / "value.py").write_text("VALUE=1\n", encoding="utf-8")
        binding = task_binding(project_key="p", workspace_key=workspace_key(project), task_id="task", task_version="1",
            definition_sha256="a" * 64, caller_instance="session", adapter="test")
        environment = patch.dict(os.environ, {"SULDE_HOME": str(self.base / "cache-home")})
        environment.start()
        self.addCleanup(environment.stop)
        with patch.object(task_context.time, "time", return_value=self.now - 40 * 86400):
            published = task_context.refresh(project, {"binding": binding, "paths": ["value.py"]},
                                             EvaluationBudget(time.monotonic() + 5))
        self.assertTrue(published["persisted"])
        base, relative = task_context.cache_location(project, binding)
        self.root = base / relative
        sha = published["object_sha256"]
        self.producer_payload = (self.root / (sha + ".detail.json")).read_bytes()
        self.producer_meta = json.loads((self.root / (sha + ".meta.json")).read_text(encoding="utf-8"))
        # Boundary fixture: duplicate real producer bytes under independent names.
        # Only references/filenames are synthesized, never a rebuild proof.
        for name in (sha + ".detail.json", sha + ".meta.json", "current.json"):
            (self.root / name).unlink()
        self.refs = {"schema": "sulde-derived-references-v1", "coverage": "complete", "sha256s": []}
        self.write_refs()

    def write_refs(self):
        (self.root / "references.json").write_text(json.dumps(self.refs), encoding="utf-8")

    def add(self, name="old", **changes):
        raw = self.producer_payload
        sha = hashlib.sha256(raw).hexdigest()
        (self.root / (name + ".detail.json")).write_bytes(raw)
        meta = {**self.producer_meta, "file": name + ".detail.json", **changes}
        (self.root / (name + ".meta.json")).write_text(json.dumps(meta), encoding="utf-8")
        return sha

    def maintenance(self, seconds=0):
        return engineering_maintenance(self.base / "home", [self.root],
            now=datetime.fromtimestamp(self.now + seconds, timezone.utc).isoformat(), persist_schedule=True)

    def slot(self, state):
        from experience_maintenance import digest
        return state["stores"][digest(str(self.root.absolute()))]

    def paged_store(self):
        for index in range(251):
            self.add("item-" + str(index).zfill(3))
        first = self.maintenance()
        self.assertEqual(first["status"], "dry_run")
        self.assertEqual(first["candidates"], 250)
        return self.base / "home/life/engineering-maintenance.json"

    def test_stable_pagination_normal_control(self):
        state = self.paged_store()
        second = self.maintenance(3601)
        self.assertEqual(second["candidates"], 1)
        self.assertIsNone(self.slot(json.loads(state.read_text(encoding="utf-8")))["cursor"])
        self.assertFalse(second["deletion_performed"])

    def assert_cursor_recovery(self, mutate):
        state = self.paged_store()
        mutate()
        before = {p.name: p.read_bytes() for p in self.root.iterdir()}
        original = os.scandir
        calls = []
        def inventory(path):
            if path == self.root:
                calls.append(path)
            return original(path)
        with patch.object(os, "scandir", side_effect=inventory):
            drift = self.maintenance(3601)
        self.assertEqual(drift["status"], "degraded")
        self.assertEqual(len(calls), 1, "no second scan inside the same maintenance budget")
        self.assertIsNone(self.slot(json.loads(state.read_text(encoding="utf-8")))["cursor"])
        self.assertEqual(self.maintenance(3602)["status"], "not_due")
        resumed = self.maintenance(7202)
        self.assertEqual(resumed["status"], "dry_run")
        self.assertLessEqual(resumed["candidates"], 250)
        self.assertFalse(resumed["deletion_performed"])
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.root.iterdir()})

    def test_added_index_invalidates_only_cursor_and_recovers(self):
        self.assert_cursor_recovery(lambda: self.add("new-index"))

    def test_removed_index_invalidates_only_cursor_and_recovers(self):
        def remove_fixture_index():
            (self.root / "item-250.meta.json").unlink()
            (self.root / "item-250.detail.json").unlink()
        self.assert_cursor_recovery(remove_fixture_index)

    def test_corrupt_cursor_is_not_reset_as_inventory_drift(self):
        state = self.paged_store()
        original = json.loads(state.read_text(encoding="utf-8"))
        for cursor in ([], {}, False, {"inventory_sha256": "f" * 64, "offset": "250"}):
            with self.subTest(cursor=cursor):
                self.slot(original)["cursor"] = cursor
                state.write_text(json.dumps(original), encoding="utf-8")
                result = self.maintenance(3601)
                self.assertEqual(result["status"], "degraded")
                self.assertEqual(self.slot(json.loads(state.read_text(encoding="utf-8")))["cursor"], cursor)
                self.assertFalse(result["deletion_performed"])

    def test_unreadable_or_corrupt_references_preserve_cursor(self):
        state = self.paged_store()
        previous = self.slot(json.loads(state.read_text(encoding="utf-8")))["cursor"]
        (self.root / "references.json").write_text("{broken", encoding="utf-8")
        self.assertEqual(self.maintenance(3601)["status"], "degraded")
        self.assertEqual(self.slot(json.loads(state.read_text(encoding="utf-8")))["cursor"], previous)
        self.write_refs()
        original = os.open
        def denied(path, *args, **kwargs):
            if path == "references.json":
                raise PermissionError("injected unreadable reference source")
            return original(path, *args, **kwargs)
        with patch.object(os, "open", side_effect=denied):
            result = self.maintenance(7202)
        self.assertEqual(result["status"], "degraded")
        self.assertEqual(self.slot(json.loads(state.read_text(encoding="utf-8")))["cursor"], previous)
        self.assertFalse(result["deletion_performed"])

    def test_normal_quarantine_readback_delay_reclaim_and_protected_bytes(self):
        self.add()
        self.add("facts", authoritative=True)
        self.add("pending", candidate_pending=True)
        self.add("wrongkind", artifact_kind="test_fact")
        self.add("open", issue_status="unresolved")
        protected = {p.name: p.read_bytes() for p in self.root.iterdir() if not p.name.startswith("old.")}
        plan = retention.engineering_plan(self.root, at=self.now)
        self.assertEqual(len(plan["candidates"]), 1)
        self.assertEqual(plan["protected"], 4)
        self.assertEqual(retention.engineering_transition(self.root, plan, "quarantine", at=self.now)["status"], "quarantined")
        with self.assertRaises(ValueError):
            retention.engineering_transition(self.root, plan, "reclaim", at=self.now + 8 * 86400)
        self.assertEqual(retention.engineering_transition(self.root, plan, "readback", at=self.now)["status"], "verified")
        with self.assertRaises(ValueError):
            retention.engineering_transition(self.root, plan, "reclaim", at=self.now + 1)
        self.assertEqual(retention.engineering_transition(self.root, plan, "reclaim", at=self.now + 8 * 86400)["status"], "reclaimed")
        self.assertEqual(retention.engineering_transition(self.root, plan, "reclaim", at=self.now + 9 * 86400)["status"], "reclaimed")
        self.assertEqual(protected, {name: (self.root / name).read_bytes() for name in protected})

    def test_new_reference_expired_plan_and_symlink_never_move(self):
        sha = self.add()
        plan = retention.engineering_plan(self.root, at=self.now)
        with self.assertRaises(ValueError):
            retention.engineering_transition(self.root, plan, "quarantine", at=self.now + 301)
        self.refs["sha256s"].append(sha)
        self.write_refs()
        with self.assertRaises(ValueError):
            retention.engineering_transition(self.root, plan, "quarantine", at=self.now)
        self.refs["sha256s"].clear()
        self.write_refs()
        source = self.root / "old.detail.json"
        held = self.base / "held.json"
        source.rename(held)
        source.symlink_to(held)
        with self.assertRaises(ValueError):
            retention.engineering_transition(self.root, plan, "quarantine", at=self.now)
        self.assertTrue(held.exists())

    def test_partial_move_restore_no_overwrite(self):
        self.add()
        plan = retention.engineering_plan(self.root, at=self.now)
        original = os.rename
        def interrupted(source, destination, **kwargs):
            if source == "old.meta.json":
                raise OSError("injected interruption after the first move")
            return original(source, destination, **kwargs)
        with patch.object(os, "rename", side_effect=interrupted):
            with self.assertRaises(OSError):
                retention.engineering_transition(self.root, plan, "quarantine", at=self.now)
        self.assertFalse((self.root / "old.detail.json").exists())
        self.assertTrue((self.root / "old.meta.json").exists())
        self.assertEqual(retention.engineering_transition(self.root, plan, "restore", at=self.now)["status"], "restored")
        self.assertTrue((self.root / "old.detail.json").exists())

    def test_interrupted_reclaim_resumes_exact_tombstones(self):
        self.add()
        plan = retention.engineering_plan(self.root, at=self.now)
        retention.engineering_transition(self.root, plan, "quarantine", at=self.now)
        retention.engineering_transition(self.root, plan, "readback", at=self.now)
        original = os.unlink
        def interrupted(name, **kwargs):
            if name == "old.meta.json":
                raise OSError("injected interruption after first deletion")
            return original(name, **kwargs)
        with patch.object(os, "unlink", side_effect=interrupted):
            with self.assertRaises(OSError):
                retention.engineering_transition(self.root, plan, "reclaim", at=self.now + 8 * 86400)
        self.assertEqual(retention.engineering_transition(self.root, plan, "reclaim", at=self.now + 9 * 86400)["status"], "reclaimed")

    def test_actual_context_cache_producer_is_protected_by_current_reference(self):
        import task_context
        from engineering_contract import EvaluationBudget, task_binding
        from requirement_evidence import workspace_key
        import time
        project = self.base / "project"
        project.mkdir()
        (project / "value.py").write_text("VALUE=1\n", encoding="utf-8")
        binding = task_binding(project_key="p", workspace_key=workspace_key(project), task_id="task", task_version="1",
            definition_sha256="a" * 64, caller_instance="session", adapter="test")
        with patch.dict(os.environ, {"SULDE_HOME": str(self.base / "home")}):
            result = task_context.refresh(project, {"binding": binding, "paths": ["value.py"]}, EvaluationBudget(time.monotonic() + 3))
            self.assertTrue(result["persisted"])
            base, relative = task_context.cache_location(project, binding)
            selected = retention.engineering_plan(base / relative, at=time.time() + 40 * 86400)
            self.assertEqual(selected["candidates"], [])
            self.assertEqual(selected["protected"], 1)

    def test_missing_reference_coverage_and_bounded_backoff(self):
        (self.root / "references.json").unlink()
        home = self.base / "home"
        stamp = datetime.fromtimestamp(self.now, timezone.utc).isoformat()
        first = engineering_maintenance(home, [self.root], now=stamp, persist_schedule=True)
        self.assertEqual(first["status"], "degraded")
        self.assertEqual(first["next_at"], self.now + 3600)
        self.assertEqual(engineering_maintenance(home, [self.root], now=stamp)["status"], "not_due")
        second = engineering_maintenance(home, [self.root], now=datetime.fromtimestamp(self.now + 3601, timezone.utc).isoformat(), persist_schedule=True)
        self.assertEqual(second["next_at"], self.now + 3601 + 86400)
        self.assertFalse(second["deletion_performed"])

    def test_sealed_reuse_never_fakes_input_closure(self):
        capability = restricted_reuse_capability("sealed-python-macos-v1", "requirement-projection-v1")
        self.assertEqual(capability["status"], "unavailable")
        self.assertFalse(capability["reuse_allowed"])
        self.assertEqual(capability["fallback"], "execute-v3")
        self.assertEqual(restricted_reuse_capability("custom", "arbitrary")["status"], "unsupported")

    def test_full_batch_schedule_state_remains_readable(self):
        for index in range(100):
            self.add("old" + str(index))
        home = self.base / "home"
        first = engineering_maintenance(home, [self.root], now=datetime.fromtimestamp(self.now, timezone.utc).isoformat(), persist_schedule=True)
        self.assertEqual(first["candidates"], 100)
        state = home / "life/engineering-maintenance.json"
        self.assertLess(state.stat().st_size, 16384)
        later = engineering_maintenance(home, [self.root], now=datetime.fromtimestamp(self.now + 86401, timezone.utc).isoformat(), persist_schedule=True)
        self.assertEqual(later["status"], "dry_run")
