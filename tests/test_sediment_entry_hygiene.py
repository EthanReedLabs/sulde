"""Actual default child entry: scan normally without modifying its runtime."""
import os
import subprocess
import sys
import unittest

from tests import test_auto_sediment as fixtures


class DenyLintBytecodeTests(unittest.TestCase):
    def test_default_subprocess_preserves_runtime_and_still_rejects_secrets(self):
        fixture = fixtures.AutoSedimentIntegrationTests("runTest")
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        before = {str(p.relative_to(fixture.repo)): p.read_bytes()
                  for parent in ("scripts", "hooks") for p in (fixture.repo / parent).rglob("*") if p.is_file()}
        environment = {**os.environ, "SULDE_KB_HOME": str(fixture.home)}
        # A parent's -B does not survive exec. Exercise the production child
        # without either environment mechanism that masks bytecode writes.
        environment.pop("PYTHONDONTWRITEBYTECODE", None)
        environment.pop("PYTHONPYCACHEPREFIX", None)
        target = fixture.repo / "knowledge/anti-patterns/0028-synthetic-existing.md"
        def scan():
            return subprocess.run([sys.executable, str(fixture.repo / "scripts/kb/kb-deny-lint.py"),
                "--repo-root", str(fixture.repo), str(target)], env=environment,
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
        normal = scan()
        self.assertEqual(normal.returncode, 0, normal.stderr + normal.stdout)
        self.assertFalse(list(fixture.repo.rglob("*.pyc")))
        after = {str(p.relative_to(fixture.repo)): p.read_bytes()
                 for parent in ("scripts", "hooks") for p in (fixture.repo / parent).rglob("*") if p.is_file()}
        self.assertEqual(after, before)
        target.write_text("Example secret: " + "sk-" + "a" * 24 + "\n", encoding="utf-8")
        rejected = scan()
        self.assertEqual(rejected.returncode, 1, rejected.stderr + rejected.stdout)
        self.assertIn("generic_sk_key", rejected.stdout)
        self.assertFalse(list(fixture.repo.rglob("*.pyc")))
