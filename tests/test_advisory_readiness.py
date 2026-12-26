"""Advisory delivery is independent of historical legacy ledger files."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(os.environ.get("SULDE_READINESS_TEST_ROOT", Path(__file__).resolve().parents[1]))
spec = importlib.util.spec_from_file_location(
    "advisory_readiness_fixture", ROOT / "tests/test_operational_readiness.py",
)
fixtures = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixtures)


class AdvisoryReadinessTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.OperationalReadinessTests(methodName="runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.f = self.fixture

    def snapshot(self):
        return {
            str(p.relative_to(self.f.home)): (
                hashlib.sha256(p.read_bytes()).hexdigest(),
                p.stat().st_mtime_ns,
            )
            for p in self.f.home.rglob("*")
            if p.is_file()
        }

    def test_normal_delivery_needs_no_contract(self):
        self.f.observe_operational_cycle()
        before = self.snapshot()
        result = self.f.readiness()
        self.assertEqual(result["host_readiness"]["status"], "interactive_ready")
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["supervision_mode"], "advisory-v1")
        self.assertFalse(result["interactive_readiness"]["execution_authority"])
        self.assertEqual(set(result["domains"]), {"artifact_generation", "scheduler", "interactive"})
        self.assertEqual(self.snapshot(), before)

    def test_corrupt_legacy_ledger_files_do_not_block_advisory_delivery(self):
        self.f.contract_path.write_text("{broken legacy json", encoding="utf-8")
        self.f.contract_path.with_suffix(".interventions.jsonl").write_bytes(b"corrupt\n")
        self.f.observe_operational_cycle()
        before = self.snapshot()
        result = self.f.readiness()
        self.assertEqual(result["status"], "ready")
        self.assertFalse(result["approval_required"])
        self.assertEqual(self.snapshot(), before)

    def test_missing_or_foreign_delivery_is_not_ready(self):
        self.assertNotEqual(self.f.readiness()["status"], "ready")
        self.f.observe_operational_cycle(session_id="different-session")
        self.assertNotEqual(self.f.readiness()["status"], "ready")

    def test_generation_drift_remains_a_failure(self):
        self.f.observe_operational_cycle()
        (self.f.runtime_root / "runtime.txt").write_text("drift", encoding="utf-8")
        result = self.f.readiness()
        self.assertEqual(result["status"], "degraded")
        self.assertIn("artifact_generation_ready", result["reasons"])

    def test_doctor_cli_reports_advisory_health_without_writes(self):
        self.f.contract_path.write_text("{broken legacy json", encoding="utf-8")
        self.f.observe_operational_cycle()
        before = self.snapshot()
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                str(ROOT / "scripts/kb/intent-guardian.py"),
                "doctor",
                "--home",
                str(self.f.home),
                "--workspace",
                str(self.f.workspace),
                "--provider",
                "codex",
                "--session-id",
                "session-one",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            env=dict(os.environ),
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["schema"], "sulde-advisory-doctor-v1")
        self.assertEqual(report["supervision_mode"], "advisory-v1")
        self.assertEqual(report["operational_readiness"]["interactive_readiness"]["status"], "ready")
        self.assertEqual(report["host_readiness"]["status"], "interactive_ready")
        self.assertEqual(report["status"], "ready")
        self.assertIn("hook_failures", report)
        self.assertIn("advisory", report["next_action"].lower())
        self.assertNotIn("Chat approval is available", report["next_action"])
        self.assertNotIn("Restart or open", report["next_action"])
        self.assertEqual(self.snapshot(), before)

    def test_installer_dry_run_describes_advice_and_has_no_writes(self):
        before = self.snapshot()
        artifact = self.f.home / "not-created-artifact"
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                str(ROOT / "scripts/release/install_codex_plugin.py"),
                "--dry-run",
                "--json",
                "--kb-home",
                str(self.f.home),
                "--artifact-root",
                str(artifact),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            env=dict(os.environ),
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["status"], "dry-run")
        self.assertEqual(report["writes"], 0)
        steps = " ".join(report["steps"])
        self.assertIn("advisory", steps)
        self.assertNotIn("MCP-write denial", steps)
        self.assertNotIn("prompt approval receipt consumption", steps)
        self.assertNotIn("restarted host event", steps)
        self.assertIn("static Skill", steps)
        self.assertFalse(artifact.exists())
        self.assertEqual(self.snapshot(), before)


if __name__ == "__main__":
    unittest.main()
