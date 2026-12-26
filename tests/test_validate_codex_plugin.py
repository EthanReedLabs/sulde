from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "release" / "validate_codex_plugin.py"
PLUGIN = ROOT / "integrations" / "codex" / "plugins" / "sulde"


class CodexPluginValidationTests(unittest.TestCase):
    def stage(self) -> Path:
        temporary = tempfile.TemporaryDirectory(prefix="validate-fixed-")
        self.addCleanup(temporary.cleanup)
        marketplace = Path(temporary.name) / "marketplace"
        result = subprocess.run(
            [sys.executable, "-S", "-B", str(ROOT / "scripts/release/stage_plugin.py"),
             "--target", "codex", "--platform", "posix", "--output", str(marketplace)],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors='replace', timeout=40,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return marketplace

    def validate(self, plugin: Path) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-S", "-B", str(SCRIPT), str(plugin)],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors='replace', timeout=40,
        )

    def test_validator_runs_without_site_packages_or_pyyaml(self) -> None:
        completed = subprocess.run(
            [sys.executable, "-S", "-B", str(SCRIPT), str(PLUGIN)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = json.loads(completed.stdout)
        self.assertEqual(result["status"], "valid")
        self.assertFalse(result["pyyaml_required"])

    def test_supplied_split_artifact_and_installed_layout(self) -> None:
        market = self.stage()
        staged = self.validate(market / "plugins/sulde")
        self.assertEqual(staged.returncode, 0, staged.stderr)
        self.assertEqual(json.loads(staged.stdout)["validated_scope"], "supplied_marketplace")
        cache = market.parent / "cache/sulde-local"
        content = cache / "sulde/content-version"
        shutil.copytree(market / "plugins/sulde", content)
        shutil.copytree(market / "plugins/sulde-hooks", cache / "sulde-hooks/1.0.0")
        installed = self.validate(content)
        self.assertEqual(installed.returncode, 0, installed.stderr)
        self.assertEqual(json.loads(installed.stdout)["validated_scope"], "supplied_plugin_and_fixed_hooks")

    def test_damaged_supplied_artifact_is_not_rebuilt(self) -> None:
        market = self.stage()
        plugin = market / "plugins/sulde"
        (plugin / "runtime/knowledge/MANIFEST.json").unlink()
        result = self.validate(plugin)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("incomplete", result.stderr)

    def test_binding_and_companion_are_checked_on_supplied_bytes(self) -> None:
        market = self.stage()
        plugin = market / "plugins/sulde"
        binding = plugin / ".codex-plugin/hook-package.json"
        original = binding.read_bytes()
        binding.write_text("{}", encoding="utf-8")
        invalid_binding = self.validate(plugin)
        self.assertNotEqual(invalid_binding.returncode, 0, invalid_binding.stdout)
        binding.write_bytes(original)
        companion = market / "plugins/sulde-hooks"
        companion.rename(market / "saved-hooks")
        missing = self.validate(plugin)
        self.assertNotEqual(missing.returncode, 0, missing.stdout)
        (market / "saved-hooks").rename(companion)
        with (companion / "hooks/hooks.json").open("a", encoding="utf-8") as stream:
            stream.write("\n")
        drifted = self.validate(plugin)
        self.assertNotEqual(drifted.returncode, 0, drifted.stdout)


if __name__ == "__main__":
    unittest.main()
