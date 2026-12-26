"""Real producer/retention entry, bounded identity reuse and effect boundaries."""
from datetime import datetime, timezone
import hashlib
import importlib.util
from importlib import metadata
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
import task_context
from engineering_contract import EvaluationBudget, task_binding
from requirement_evidence import workspace_key

SOURCE = Path(os.environ.get("SULDE_RETENTION_TEST_SOURCE", ROOT / "scripts/kb/derived-details.py"))
spec = importlib.util.spec_from_file_location("retention_generator_scope", SOURCE)
retention = importlib.util.module_from_spec(spec)
spec.loader.exec_module(retention)


class GeneratorScopeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="retention-generator-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.project = self.base / "project"
        self.project.mkdir()
        (self.project / "value.py").write_text("VALUE = 1\n", encoding="utf-8")
        environment = patch.dict(os.environ, {"SULDE_HOME": str(self.base / "sulde")})
        environment.start()
        self.addCleanup(environment.stop)
        self.now = datetime(2026, 11, 11, tzinfo=timezone.utc).timestamp()
        binding = task_binding(project_key="retention", workspace_key=workspace_key(self.project),
            task_id="identity-scope", task_version="1", definition_sha256="a" * 64,
            caller_instance="fixture", adapter="test")
        with patch.object(task_context.time, "time", return_value=self.now - 40 * 86400):
            produced = task_context.refresh(self.project, {"binding": binding, "paths": ["value.py"]},
                                           EvaluationBudget(time.monotonic() + 5))
        self.assertTrue(produced["persisted"], produced)
        base, location = task_context.cache_location(self.project, binding)
        self.store = base / location
        sha = produced["object_sha256"]
        raw = (self.store / (sha + ".detail.json")).read_bytes()
        original_meta = json.loads((self.store / (sha + ".meta.json")).read_text())
        # Copies are synthetic names over actual producer bytes/recipes. Only
        # this temporary fixture's live pointer is retired; no real cache touched.
        for name in (sha + ".detail.json", sha + ".meta.json", "current.json"):
            (self.store / name).unlink()
        (self.store / "references.json").write_text(json.dumps({
            "schema": "sulde-derived-references-v1", "coverage": "complete", "sha256s": []}))
        for number in range(4):
            name = f"row{number}"
            (self.store / (name + ".detail.json")).write_bytes(raw)
            (self.store / (name + ".meta.json")).write_text(json.dumps({
                **original_meta, "file": name + ".detail.json"}))
        self.drifted = False
        self.version = metadata.version

    def version_after_external_change(self, package):
        value = self.version(package)
        return value + ".identity-drift" if self.drifted and package == "tree-sitter" else value

    def plan(self):
        return retention.engineering_plan(self.store, at=self.now)

    def quarantine(self):
        plan = self.plan()
        self.assertEqual(len(plan["candidates"]), 4)
        self.assertEqual(retention.engineering_transition(self.store, plan, "quarantine", at=self.now)["status"], "quarantined")
        return plan, self.store / ".quarantine" / plan["plan_id"]

    def test_real_plan_reuses_generator_within_each_invocation_only(self):
        self.assertEqual(len(self.plan()["candidates"]), 4)  # Valid normal control.
        with patch.object(task_context, "generator", wraps=task_context.generator) as generate:
            self.assertEqual(len(self.plan()["candidates"]), 4)
            first_calls = generate.call_count
            self.assertLessEqual(first_calls, 3)  # Initial identity, actual rebuild, final publication check.
            self.assertEqual(len(self.plan()["candidates"]), 4)
            self.assertGreater(generate.call_count, first_calls)
            self.assertLessEqual(generate.call_count - first_calls, 3)

    def test_identity_changes_during_plan_reject_publication(self):
        self.assertEqual(len(self.plan()["candidates"]), 4)
        before = {p.name: p.read_bytes() for p in self.store.iterdir()}
        read = retention._read_at
        def drift(root, name, *args):
            result = read(root, name, *args)
            if name == "row2.meta.json":
                self.drifted = True
            return result
        with patch.object(retention, "_read_at", side_effect=drift), \
                patch.object(metadata, "version", side_effect=self.version_after_external_change):
            with self.assertRaisesRegex(ValueError, "unsupported_generator"):
                self.plan()
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.store.iterdir()})

    def test_readback_rechecks_after_last_read_before_verified_publication(self):
        plan, quarantine = self.quarantine()
        before = {p.name: p.read_bytes() for p in quarantine.iterdir()}
        read = retention._read_at
        def drift(root, name, *args):
            result = read(root, name, *args)
            if name == ".quarantine/" + plan["plan_id"] + "/row3.meta.json":
                self.drifted = True
            return result
        with patch.object(retention, "_read_at", side_effect=drift), \
                patch.object(metadata, "version", side_effect=self.version_after_external_change):
            with self.assertRaisesRegex(ValueError, "unsupported_generator"):
                retention.engineering_transition(self.store, plan, "readback", at=self.now)
        self.assertEqual(before, {p.name: p.read_bytes() for p in quarantine.iterdir()})

    def test_reclaim_rechecks_after_tombstone_before_actual_unlink(self):
        plan, quarantine = self.quarantine()
        self.assertEqual(retention.engineering_transition(self.store, plan, "readback", at=self.now)["status"], "verified")
        names = {row[field] for row in plan["candidates"] for field in ("file", "manifest")}
        before = {name: (quarantine / name).read_bytes() for name in names}
        write, unlink, deleted = retention._write_at, os.unlink, []
        def drift(fd, name, value):
            result = write(fd, name, value)
            if value.get("status") == "reclaiming":
                self.drifted = True
            return result
        def observe_unlink(name, *args, **kwargs):
            if name in names:
                deleted.append(name)
            return unlink(name, *args, **kwargs)
        with patch.object(retention, "_write_at", side_effect=drift), \
                patch.object(metadata, "version", side_effect=self.version_after_external_change), \
                patch.object(os, "unlink", side_effect=observe_unlink):
            with self.assertRaisesRegex(ValueError, "unsupported_generator"):
                retention.engineering_transition(self.store, plan, "reclaim", at=self.now + 8 * 86400)
        self.assertEqual(deleted, [])
        self.assertEqual(before, {name: (quarantine / name).read_bytes() for name in names})

    def test_transition_does_not_borrow_identity_from_earlier_plan(self):
        plan = self.plan()
        self.assertEqual(len(plan["candidates"]), 4)
        before = {p.name: p.read_bytes() for p in self.store.iterdir()}
        self.drifted = True
        with patch.object(metadata, "version", side_effect=self.version_after_external_change):
            with self.assertRaisesRegex(ValueError, "retention source or reference drift"):
                retention.engineering_transition(self.store, plan, "quarantine", at=self.now)
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.store.iterdir()})


if __name__ == "__main__":
    unittest.main()
