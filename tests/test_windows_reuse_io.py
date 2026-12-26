"""Native Windows source/cache -> Hook behavior, without production data."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/kb"))
from engineering_contract import EvaluationBudget
import requirement_evidence as evidence
import reuse_cache as cache


@unittest.skipUnless(os.name == "nt", "native Windows I/O boundary")
class WindowsReuseIOTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="sulde-win-reuse-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        self.environment = {**os.environ, "SULDE_HOME": str(self.root / "product"),
                            "SULDE_KB_HOME": str(self.root / "kb"),
                            "SULDE_SOURCE_ROOT": str(ROOT), "SULDE_ACTIVE_RUNTIME_ROOT": str(ROOT),
                            "PYTHONDONTWRITEBYTECODE": "1"}
        patch = mock.patch.dict(os.environ, self.environment)
        patch.start()
        self.addCleanup(patch.stop)

    def budget(self):
        return EvaluationBudget(time.monotonic() + 3)

    def test_actual_hook_delivers_source_candidate(self):
        # A legacy host code page must not corrupt the UTF-8 Hook wire protocol.
        self.environment["PYTHONIOENCODING"] = "gbk"
        (self.project / "BasePage.py").write_text("class BasePage:\n    pass\n", encoding="utf-8")
        payload = {"client": "fixture", "session_id": "stage", "cwd": str(self.project),
                   "call_id": "write", "tool_name": "Write", "tool_input": {"file_path": "Page.py"}}
        for entry in (["-S", "-B", str(ROOT / "hooks/pre_tool_use.py")],
                      ["-B", str(ROOT / "hooks/run_hook.py"), "pre_tool_use.py"]):
            # Each real entry has independent delivery metadata, not a replay.
            payload["session_id"] += "-next"
            result = subprocess.run([sys.executable, *entry], input=json.dumps(payload),
                                    cwd=self.project, env=self.environment, capture_output=True,
                                    text=True, encoding="utf-8", errors="replace", timeout=8,
                                    creationflags=subprocess.CREATE_NO_WINDOW)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(result.stdout.strip(), result.stderr)
            body = json.loads(result.stdout)
            self.assertIn('"BasePage.py":', body["hookSpecificOutput"]["additionalContext"])
            self.assertIn("主动复用辅助", body["hookSpecificOutput"]["additionalContext"])
            self.assertNotIn("permissionDecision", result.stdout)
            self.assertNotIn("reuse_advice_unavailable", result.stderr)

    def test_cache_cas_and_epoch_survive_real_disk_roundtrip(self):
        key = "a" * 64
        self.assertEqual(cache.load(key), ({}, None))
        epoch = cache.reset_epoch(key)
        self.assertEqual(cache.epoch(key), epoch)
        self.assertTrue(cache.save(key, None, {"epoch": epoch, "pending": {"call": ["Page.py"]}}))
        value, token = cache.load(key)
        self.assertIsNotNone(token)
        self.assertFalse(cache.save(key, "stale", {"lost": True}))
        self.assertEqual(cache.load(key), (value, token))
        self.assertTrue(cache.save(key, token, {"epoch": epoch, "pending": {}}))
        self.assertNotEqual(cache.reset_epoch(key), epoch)

    def test_source_limits_and_snapshot_revalidation(self):
        path = self.project / "source.py"
        path.write_bytes(b"original")
        self.assertEqual(evidence.read_bytes(self.project, "source.py", self.budget(), max_bytes=8), b"original")
        with self.assertRaises(ValueError):
            evidence.read_bytes(self.project, "source.py", self.budget(), max_bytes=7)
        budget = self.budget()
        with evidence.FrozenReadSet(budget) as snapshot:
            with snapshot.domain("fixture"):
                self.assertEqual(evidence.read_bytes(self.project, "source.py", budget), b"original")
            path.write_bytes(b"changed contents")
            result = snapshot.finish()
        self.assertIn("fixture", result["changed_domains"])

    def test_source_hard_link_is_not_accepted(self):
        from tests.windows_fixtures import hardlinked_pair
        with hardlinked_pair() as (root, original, alias):
            self.assertEqual((root / original).stat().st_nlink, 2)
            self.assertTrue(os.path.samefile(root / original, root / alias))
            with self.assertRaises((OSError, ValueError)):
                evidence.read_bytes(root, alias, self.budget())
            self.assertEqual((root / original).read_bytes(), b"untouched")

    def test_file_readers_keep_the_callers_explicit_byte_limit(self):
        import runtime_adapters
        import sealed_projection
        from engineering_contract import DEFAULT_LIMITS
        size = DEFAULT_LIMITS["read_bytes"] + 1
        path = self.project / "larger-than-observation-budget.bin"
        path.write_bytes(b"x" * size)
        for reader in (runtime_adapters._read_file, sealed_projection.file_bytes):
            with self.subTest(reader=reader.__module__):
                self.assertEqual(len(reader(path, size)), size)
                with self.assertRaises((ValueError, sealed_projection.Unavailable)):
                    reader(path, size - 1)


if __name__ == "__main__":
    unittest.main()
