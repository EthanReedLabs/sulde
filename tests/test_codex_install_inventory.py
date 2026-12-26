"""Installed identity queries must not depend on the available remote catalog."""
from __future__ import annotations

from contextlib import contextmanager
import json
import copy
import os
import sys
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from tests import test_codex_plugin_install as fixture


SOURCE_ROOT = Path(os.environ.get("SULDE_INVENTORY_SOURCE_ROOT", str(fixture.ROOT)))


def load_installer():
    with mock.patch.object(fixture, "INSTALLER", SOURCE_ROOT / "scripts/release/install_codex_plugin.py"):
        return fixture.load_installer()


@contextmanager
def policy_fixture():
    # Reuse the tested native configuration boundary; do not create another
    # partial TOML/config RPC stub for the inventory failure path.
    from tests.test_codex_config_preservation import ConfigurationInstallTests
    configured = ConfigurationInstallTests()
    configured.setUp()
    try:
        yield configured
    finally:
        configured.tearDown()


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.installer = load_installer()
        self.temp = tempfile.TemporaryDirectory(prefix="sulde-inventory-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.plugin = self.root / "source with spaces" / "plugins/sulde"
        self.plugin.mkdir(parents=True)
        self.row = {
            "pluginId": "sulde@sulde-local", "name": "sulde",
            "marketplaceName": "sulde-local", "version": self.installer.plugin_version(),
            "installed": True, "enabled": True,
            "source": {"source": "local", "path": str(self.plugin)},
        }
        self.document = {"installed": [self.row], "available": []}
        self.calls = []

    def host(self, command, *, check=False, timeout=30, catalog_available=True):
        self.calls.append(command[1:])
        if command[1:] == ["plugin", "marketplace", "list"]:
            output = "MARKETPLACE  ROOT\n"
        elif (command[1:] == ["plugin", "list", "--json"]
              or Path(command[-2]).name == "codex_installed_inventory.py"):
            output = json.dumps(self.document)
        elif command[1:] == ["plugin", "list"]:
            if not catalog_available:
                return self.installer.CommandResult(tuple(command), 72, "", "remote available catalog unavailable")
            output = "PLUGIN  STATUS  VERSION  PATH\n"
            for row in self.document["installed"]:
                output += f'{row["pluginId"]}  installed, enabled  {row["version"]}  {row["source"]["path"]}\n'
        else:
            self.fail(f"unexpected query: {command}")
        return self.installer.CommandResult(tuple(command), 0, output, "")

    def test_normal_control_identity_and_absence(self):
        for reader in (self.installer.current_plugin_installation, self.installer._stable_registry_installation):
            self.document["installed"] = [self.row]
            self.assertEqual(reader("codex", self.host), (self.row["version"], self.plugin))
            self.document["installed"] = []
            self.assertIsNone(reader("codex", self.host))

    def test_catalog_outage_does_not_hide_installed_identity(self):
        def host(command, **kwargs):
            return self.host(command, **kwargs, catalog_available=False)
        for reader in (self.installer.current_plugin_installation, self.installer._stable_registry_installation):
            self.assertEqual(reader("codex", host), (self.row["version"], self.plugin))
        self.assertEqual(len(self.calls), 2)
        self.assertTrue(all(Path(args[-2]).name == "codex_installed_inventory.py" for args in self.calls))

    def test_installed_query_does_not_depend_on_cli_catalog_liveness(self):
        def host(command, **kwargs):
            if command[1:3] == ["plugin", "list"]:
                raise self.installer.InstallError("CLI installed inventory timed out")
            self.assertEqual(Path(command[-2]).name, "codex_installed_inventory.py")
            self.assertEqual(command[-1], "codex")
            return self.installer.CommandResult(tuple(command), 0, json.dumps(self.document), "")
        self.assertEqual(self.installer.current_plugin_installation("codex", host),
                         (self.row["version"], self.plugin))

    def test_available_sulde_is_not_an_installation(self):
        self.document = {"installed": [], "available": [self.row]}
        for reader in (self.installer.current_plugin_installation, self.installer._stable_registry_installation):
            self.assertIsNone(reader("codex", self.host))

    def test_registry_corruption_and_command_failure_are_not_absence(self):
        for output, code in (("bad JSON", 0), ('{"installed":null}', 0), ('{"installed":[]}', 1)):
            for reader in (self.installer.current_plugin_installation, self.installer._stable_registry_installation):
                with self.subTest(output=output, code=code, reader=reader.__name__):
                    def host(command, **kwargs):
                        return self.installer.CommandResult(tuple(command), code, output, "failure" if code else "")
                    with self.assertRaises(self.installer.InstallError):
                        reader("codex", host)

    def test_native_query_failure_keeps_private_diagnostic_without_retry_or_fallback(self):
        calls = []
        diagnostic = "native installed inventory unavailable: native plugin/installed timed out\n"
        def host(command, **kwargs):
            calls.append(command)
            return self.installer.CommandResult(tuple(command), 1, "", diagnostic)
        with self.assertRaises(self.installer.InstallQueryError) as raised:
            self.installer.current_plugin_installation("codex", host)
        expected = [sys.executable, "-B", str(self.installer.ROOT / "scripts/release/codex_installed_inventory.py"), "codex"]
        self.assertEqual(calls, [expected])
        recorded = raised.exception.query_diagnostic
        self.assertEqual(recorded["command"], expected)
        self.assertEqual(recorded["query"], "installed_inventory")
        self.assertEqual(recorded["reason"], "query_exit")
        self.assertEqual(recorded["returncode"], 1)
        self.assertEqual(recorded["stdout"], "")
        self.assertEqual(recorded["stderr"], diagnostic)
        public = str(raised.exception)
        for text in ("installed_inventory", "query_exit", "exit=1"):
            self.assertIn(text, public)
        self.assertNotIn(diagnostic.strip(), public)

    def test_duplicate_and_cross_marketplace_sulde_are_ambiguous(self):
        other = {**self.row, "pluginId": "sulde@other", "marketplaceName": "other"}
        for rows in ([self.row, self.row], [self.row, other], [other]):
            self.document["installed"] = rows
            for reader in (self.installer.current_plugin_installation, self.installer._stable_registry_installation):
                with self.subTest(rows=rows, reader=reader.__name__):
                    with self.assertRaises(self.installer.InstallError):
                        reader("codex", self.host)

    def test_source_and_identity_validation_are_preserved(self):
        for change in ({"installed": False}, {"version": ""}, {"name": "renamed"},
                       {"source": {"source": "local", "path": "relative"}},
                       {"source": {"source": "remote", "path": str(self.plugin)}},
                       {"marketplaceName": "other"}):
            self.document["installed"] = [{**self.row, **change}]
            for reader in (self.installer.current_plugin_installation, self.installer._stable_registry_installation):
                with self.subTest(change=change, reader=reader.__name__):
                    with self.assertRaises(self.installer.InstallError):
                        reader("codex", self.host)

    def test_recheck_observes_new_registration_without_cached_projection(self):
        before = self.installer.deployment_cas_snapshot(self.root / "kb", "codex", self.host)
        self.row["version"] = "changed"
        with self.assertRaisesRegex(self.installer.InstallError, "prestate drifted"):
            self.installer._assert_deployment_cas(before, kb_home=self.root / "kb", codex="codex", runner=self.host)

    def test_enabled_verification_requires_exact_version_and_boolean(self):
        self.installer._verify_enabled_plugin("codex", self.host)
        for change in ({"enabled": False}, {"enabled": "true"}, {"enabled": None},
                       {"version": self.row["version"] + "-other"}):
            self.document["installed"] = [{**self.row, **change}]
            with self.subTest(change=change), self.assertRaises(self.installer.InstallError):
                self.installer._verify_enabled_plugin("codex", self.host)
        self.document["installed"] = []
        with self.assertRaises(self.installer.InstallError):
            self.installer._verify_enabled_plugin("codex", self.host)


class NativeInventoryTests(unittest.TestCase):
    def setUp(self):
        self.installer = load_installer()
        import codex_installed_inventory
        self.native = codex_installed_inventory
        self.plugin = {"id": "sulde@sulde-local", "name": "sulde", "localVersion": "1.2.3",
            "version": "advertised-not-installed", "source": {"type": "local", "path": "/tmp/source with spaces"},
            "installed": True, "enabled": True}
        self.payload = {"marketplaces": [{"name": "sulde-local", "plugins": [self.plugin]}],
                        "marketplaceLoadErrors": []}

    def test_native_shape_uses_installed_version_not_advertised_version(self):
        row = self.native.project(self.payload)["installed"][0]
        self.assertEqual(row["version"], "1.2.3")
        self.assertEqual(row["source"], {"source": "local", "path": "/tmp/source with spaces"})
        self.plugin.pop("localVersion")
        self.assertIsNone(self.native.project(self.payload)["installed"][0]["version"])

    def test_all_markets_and_source_kinds_remain_visible(self):
        for kind in ("remote", "git", "npm"):
            self.payload["marketplaces"].append({"name": kind, "plugins": [
                {**self.plugin, "id": "sulde@" + kind, "source": {"type": kind}}]})
        rows = self.native.project(self.payload)["installed"]
        self.assertEqual({r["marketplaceName"] for r in rows}, {"sulde-local", "remote", "git", "npm"})
        def host(command, **kwargs):
            return self.installer.CommandResult(tuple(command), 0, json.dumps({"installed": rows}), "")
        with self.assertRaises(self.installer.InstallError):
            self.installer.current_plugin_installation("codex", host)

    def test_partial_or_malformed_response_is_not_empty_inventory(self):
        for payload in (None, {}, {"marketplaces": None}, {"marketplaces": [None]},
                        {"marketplaces": [], "marketplaceLoadErrors": [{"message": "unreadable"}]},
                        {"marketplaces": [], "marketplaceLoadErrors": None}):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                self.native.project(payload)
        self.assertEqual(self.native.project({"marketplaces": []})["installed"], [])

    def test_invalid_rows_rejected_and_disabled_preserved(self):
        for change in ({"installed": False}, {"enabled": "true"}, {"id": None}, {"name": ""},
                       {"source": None}, {"source": {"type": "unrecognized"}}):
            payload = copy.deepcopy(self.payload)
            payload["marketplaces"][0]["plugins"][0].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.native.project(payload)
        self.plugin["enabled"] = False
        self.assertIs(self.native.project(self.payload)["installed"][0]["enabled"], False)

    def test_query_uses_current_scope_and_closes_on_invalid_response(self):
        for payload in (self.payload, {"marketplaces": None}):
            factory = mock.MagicMock()
            client = factory.return_value.__enter__.return_value
            client.call.return_value = payload
            with mock.patch.object(self.native, "NativeClient", factory):
                if payload == self.payload:
                    self.native.query("codex")
                else:
                    with self.assertRaises(ValueError):
                        self.native.query("codex")
            factory.assert_called_once_with("codex", timeout=10)
            client.call.assert_called_once_with("plugin/installed", {"cwds": [str(Path.cwd().resolve())]})
            factory.return_value.__exit__.assert_called_once()


@unittest.skipIf(os.name == "nt", "POSIX isolated installer fixture")
class InventoryEntryTests(fixture.CodexPluginInstallFixture, unittest.TestCase):
    hook_protocol = "stable-v1"

    def setUp(self):
        super().setUp()
        patch = mock.patch.multiple(
            fixture, ROOT=SOURCE_ROOT,
            INSTALLER=SOURCE_ROOT / "scripts/release/install_codex_plugin.py",
            STAGER=SOURCE_ROOT / "scripts/release/stage_plugin.py",
        )
        patch.start()
        self.addCleanup(patch.stop)

    def test_normal_cli_control(self):
        with policy_fixture() as configured:
            before = configured.settings()
            result = configured.run_installer()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(json.loads(result.stdout)["smoke"]["plugin_list_verified"])
            self.assertEqual(configured.settings(), before)

    def test_catalog_outage_allows_fresh_install_and_stable_update(self):
        calls = self.root / "list-calls.jsonl"
        environment = {"FAKE_CODEX_CATALOG_UNAVAILABLE": "1", "FAKE_CODEX_INSTALLED_CLI_UNAVAILABLE": "1",
                       "FAKE_CODEX_LIST_LOG": str(calls)}
        for expected in ("fresh_install", "stable_update"):
            result = self.run_installer(extra_environment=environment)
            self.assertEqual(result.returncode, 0, result.stderr)
            payload = json.loads(result.stdout)
            self.assertEqual(payload["hook_entry_migration"]["status"], expected)
            self.assertTrue(payload["smoke"]["plugin_list_verified"])
        queried = [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()]
        self.assertTrue(queried)
        self.assertTrue(all(args == ["plugin/installed"] for args in queried), queried)

    def test_disabled_registration_fails_smoke_and_rolls_back(self):
        with policy_fixture() as configured:
            before = configured.settings()
            result = configured.run_installer(extra_environment={"FAKE_CODEX_REGISTRY_DISABLED": "1"})
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("expected enabled version", result.stderr)
            state = json.loads(configured.state.read_text(encoding="utf-8"))
            self.assertIsNone(state["installed"])
            self.assertIsNone(state["marketplace"])
            self.assertEqual(state["effects"].get("plugin_add", 0), 1)
            self.assertEqual(state["effects"].get("marketplace_remove", 0), 1)
            self.assertEqual(state["effects"].get("plugin_remove", 0), 0)
            self.assertEqual(configured.settings(), before)
            self.assertFalse((configured.kb_home / ".install-recovery/active.json").exists())
            cache = configured.codex_home / "plugins/cache/sulde-local/sulde"
            self.assertFalse((cache / load_installer().plugin_version()).exists())


if __name__ == "__main__":
    unittest.main()
