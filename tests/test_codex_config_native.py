"""Opt-in native registry/config check; isolated HOME, no model or scheduler.

SULDE_TEST_CONFIG_CODEX must identify the exact CLI to exercise. The production
transaction CLI and its crash recovery are covered by test_fixed_hook_install.
"""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts/release"))
import codex_plugin_config as config_guard
from tests.test_codex_plugin_install import load_installer

CLI = os.environ.get("SULDE_TEST_CONFIG_CODEX")


@unittest.skipUnless(CLI, "explicit native configuration fixture CLI required")
class NativeConfigurationTests(unittest.TestCase):
    def test_update_preserves_policy_and_remove_is_detected(self):
        self.assertTrue(Path(CLI).is_absolute() and Path(CLI).is_file())
        installer = load_installer()
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            home, codex_home, market = root / "home", root / "codex", root / "market"
            home.mkdir()
            codex_home.mkdir()
            plugin = market / "plugins/sulde/.codex-plugin/plugin.json"
            plugin.parent.mkdir(parents=True)
            plugin.write_text(json.dumps({"name": "sulde", "version": "1.0.0",
                "description": "isolated configuration preservation fixture"}), encoding="utf-8")
            catalog = market / ".agents/plugins/marketplace.json"
            catalog.parent.mkdir(parents=True)
            catalog.write_text(json.dumps({"name": "sulde-local", "plugins": [{
                "name": "sulde", "source": {"source": "local", "path": "./plugins/sulde"}}]}), encoding="utf-8")
            config = codex_home / "config.toml"
            config.write_text('''[plugins."sulde@sulde-local"]
enabled = true
future_user_option = { keep = true, variants = ["one", "two"] }
[plugins."sulde@sulde-local".mcp_servers.sulde_kb.tools.kb_get]
approval_mode = "approve"
[plugins."other@other"]
enabled = false
''', encoding="utf-8")
            environment = {"HOME": str(home), "CODEX_HOME": str(codex_home),
                           "PYTHONDONTWRITEBYTECODE": "1"}
            with mock.patch.dict(os.environ, environment):
                start = time.monotonic()
                plan, snapshot = config_guard.prepare(codex=CLI, codex_home=codex_home, cwd=root)
                prepare_seconds = time.monotonic() - start
                expected = {"keep": True, "variants": ["one", "two"]}
                self.assertEqual(snapshot["plugins"]["sulde@sulde-local"]["future_user_option"], expected)
                # No configuration change: do not launch another native reader.
                start = time.monotonic()
                with mock.patch.object(config_guard, "NativeClient", side_effect=AssertionError("extra read")):
                    self.assertEqual(config_guard.verify(plan, codex=CLI, cwd=root)["status"], "preserved")
                fastpath_seconds = time.monotonic() - start
                installer._registry_add(CLI, market, installer.run_command, expected_version="1.0.0")
                descriptor = {"expected_postconditions": {"plugin_configuration": plan}}
                installer._registry_detach_for_transaction(descriptor, codex=CLI, runner=installer.run_command)
                installer._registry_add(CLI, market, installer.run_command, expected_version="1.0.0")
                observed = config_guard.verify(plan, codex=CLI, cwd=root)
                self.assertEqual(observed["status"], "preserved")
                self.assertIn('[plugins."other@other"]', config.read_text(encoding="utf-8"))
                # Exact former producer operation, only in this private fixture.
                installer._registry_remove(CLI, installer.run_command)
                with self.assertRaisesRegex(config_guard.ConfigurationError, "continuity_changed"):
                    config_guard.verify(plan, codex=CLI, cwd=root)
                print(json.dumps({"native_binary_sha256": hashlib.sha256(Path(CLI).read_bytes()).hexdigest(),
                    "prepare_seconds": prepare_seconds, "unchanged_verify_seconds": fastpath_seconds,
                    "model_calls": 0, "normal": "preserved", "legacy_remove": "detected"}), flush=True)


if __name__ == "__main__":
    unittest.main()
