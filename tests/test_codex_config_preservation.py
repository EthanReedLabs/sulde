"""User configuration invariants through the real installer and fake native I/O.

The fake native configuration layer uses JSON, while native CLI probes separately
exercise real TOML. Production consumers only use the native config/read reply.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from tests.test_codex_plugin_install import CodexPluginInstallFixture

if os.name == "nt":
    from tests.windows_config_fixture import WindowsConfigurationInstallFixture as ConfigurationInstallFixture
else:
    ConfigurationInstallFixture = CodexPluginInstallFixture

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts/release"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts/kb"))
import codex_plugin_config as config_guard


POLICY = {"mcp_servers": {"sulde_kb": {"tools": {
    "kb_get": {"approval_mode": "approve"},
    "future_tool": {"approval_mode": "prompt", "custom": ["keep", 7]},
}}}, "future_user_option": {"keep": True}}


class ConfigurationInstallTests(ConfigurationInstallFixture, unittest.TestCase):
    hook_protocol = "stable-v1"

    def setUp(self):
        super().setUp()
        self.config = self.codex_home / "config.toml"
        self.config.write_text(json.dumps({"plugins": {
            "sulde@sulde-local": {"enabled": True, **POLICY},
            "other@other": {"enabled": False, "keep": 42},
        }, "profile": "original"}), encoding="utf-8")
        if os.name == "nt":
            return
        code = self.fake.read_text(encoding="utf-8")
        code = code.replace('args = sys.argv[1:]', '''
config_path = Path(os.environ["CODEX_HOME"]) / "config.toml"
def user_config():
    return json.loads(config_path.read_text(encoding="utf-8")) if config_path.exists() else {}
def save_config(value):
    config_path.write_text(json.dumps(value), encoding="utf-8")
args = sys.argv[1:]
''')
        code = code.replace('elif args[:2] == ["plugin", "remove"]:', '''
elif args[:2] == ["plugin", "remove"]:
    value = user_config()
    value.setdefault("plugins", {}).pop(args[2], None)
    save_config(value)
''')
        code = code.replace('elif args[:2] == ["plugin", "add"]:', '''
elif args[:2] == ["plugin", "add"]:
    value = user_config()
    value.setdefault("plugins", {}).setdefault(args[2], {})["enabled"] = True
    if os.environ.get("FAKE_DROP_PLUGIN_POLICY") == "1":
        value["plugins"][args[2]].pop("mcp_servers", None)
    if os.environ.get("FAKE_CHANGE_UNRELATED") == "1":
        value["profile"] = "user-concurrent"
    if os.environ.get("FAKE_CHANGE_PLUGIN_POLICY") == "1":
        value["plugins"][args[2]]["future_user_option"] = {"keep": "user-concurrent"}
    save_config(value)
''')
        code = code.replace('elif method == "plugin/installed":', '''
        elif method == "config/read":
            import hashlib
            raw = config_path.read_bytes()
            response = {"layers": [{"name": {"type": "user", "file": str(config_path), "profile": None},
                "version": hashlib.sha256(raw).hexdigest(), "config": user_config()}]}
            print(json.dumps({"id": request["id"], "result": response}), flush=True)
        elif method == "plugin/installed":
'''.lstrip())
        self.fake.write_text(code, encoding="utf-8")

    def settings(self):
        return json.loads(self.config.read_text(encoding="utf-8"))

    def test_normal_host_control_preserves_nondefault_policy(self):
        # This unchanged normal path distinguishes a valid fixture from a
        # failure in the installer: ordinary reads cannot remove configuration.
        import subprocess
        env = {**os.environ, "FAKE_CODEX_STATE": str(self.state)}
        before = self.settings()
        if os.name == "nt":
            result = self.run_host_read()
        else:
            result = subprocess.run([str(self.fake), "plugin", "list", "--json"],
                env=env, text=True, encoding="utf-8", errors="replace", capture_output=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(before, self.settings())

    def test_install_preserves_all_plugin_settings(self):
        before = self.settings()
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(before, self.settings())
        state = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(state["effects"].get("plugin_remove", 0), 0)
        self.assertEqual(json.loads(result.stdout)["configuration_continuity"]["status"], "preserved")

    def test_unrelated_concurrent_config_change_survives_install(self):
        result = self.run_installer(extra_environment={"FAKE_CHANGE_UNRELATED": "1"})
        self.assertEqual(result.returncode, 0, result.stderr)
        observed = self.settings()
        self.assertEqual(observed["profile"], "user-concurrent")
        self.assertEqual(observed["plugins"]["sulde@sulde-local"], {"enabled": True, **POLICY})

    def test_exit_zero_native_config_loss_never_reports_install_success(self):
        result = self.run_installer(extra_environment={"FAKE_DROP_PLUGIN_POLICY": "1"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("plugin_configuration_continuity_changed", result.stderr)
        self.assertNotIn("future_user_option", result.stderr)
        self.assertNotIn("mcp_servers", self.settings()["plugins"]["sulde@sulde-local"])
        self.assertTrue((self.kb_home / ".install-recovery/active.json").exists())

    def test_concurrent_plugin_policy_change_is_reported_not_overwritten(self):
        result = self.run_installer(extra_environment={"FAKE_CHANGE_PLUGIN_POLICY": "1"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("plugin_configuration_continuity_changed", result.stderr)
        self.assertEqual(self.settings()["plugins"]["sulde@sulde-local"]["future_user_option"],
                         {"keep": "user-concurrent"})

    def test_rollback_and_recover_keep_policy(self):
        before = self.settings()
        first = self.run_installer()
        self.assertEqual(first.returncode, 0, first.stderr)
        result = self.run_installer(failpoint="registry.after_remove")
        self.assertEqual(result.returncode, 86, result.stderr)
        self.assertEqual(self.settings(), before)
        recovered = self.run_installer(recover_only=True)
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assertEqual(self.settings(), before)

    def test_recovery_without_prestate_survives_recovery_interruption(self):
        before = self.settings()
        crashed = self.run_installer(failpoint="transaction.after_active")
        self.assertEqual(crashed.returncode, 86, crashed.stderr)
        active = self.kb_home / ".install-recovery/active.json"
        identity = json.loads(active.read_text(encoding="utf-8"))
        transaction = active.parent / "transactions" / identity["transaction_id"]
        self.assertEqual((transaction / "journal.jsonl").read_bytes(), b"")
        self.assertFalse((transaction / config_guard.PRIVATE_FILE).exists())
        interrupted = self.run_installer(recover_only=True,
            extra_environment={"SULDE_INSTALL_FAILPOINT": "journal.after.rolled_back"})
        self.assertEqual(interrupted.returncode, 86, interrupted.stderr)
        self.assertTrue(active.exists())
        stages = [json.loads(row)["stage"] for row in (transaction / "journal.jsonl").read_text(
            encoding="utf-8").splitlines()]
        self.assertEqual(stages, ["rollback_started", "rolled_back"])
        self.assertEqual(self.settings(), before)
        for _ in range(2):
            recovered = self.run_installer(recover_only=True)
            self.assertEqual(recovered.returncode, 0, recovered.stderr)
            self.assertEqual(self.settings(), before)
        self.assertFalse(active.exists())

    def test_missing_prestate_after_prepared_retains_recovery(self):
        before = self.settings()
        crashed = self.run_installer(failpoint="journal.after.prepared")
        self.assertEqual(crashed.returncode, 86, crashed.stderr)
        active = self.kb_home / ".install-recovery/active.json"
        identity = json.loads(active.read_text(encoding="utf-8"))
        transaction = active.parent / "transactions" / identity["transaction_id"]
        private = transaction / config_guard.PRIVATE_FILE
        self.assertTrue(private.is_file())
        private.unlink()  # Inject evidence loss after forward preparation.
        recovered = self.run_installer(recover_only=True)
        self.assertNotEqual(recovered.returncode, 0)
        self.assertIn("plugin_configuration_prestate_invalid", recovered.stderr)
        self.assertTrue(active.exists())
        self.assertEqual(self.settings(), before)


class ConfigurationSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.path = self.root / "config.toml"
        self.original = {"plugins": {"sulde@sulde-local": {"enabled": False, **POLICY}},
                         "profile": "original"}
        self.write(self.original)
        self.calls = []
        test = self

        class Client:
            def __init__(self, codex):
                test.calls.append(codex)
            def __enter__(self):
                return self
            def __exit__(self, *_args):
                return None
            def call(self, method, params):
                test.assertEqual(method, "config/read")
                return {"layers": [{"name": {"type": "user", "file": str(test.path), "profile": None},
                    "version": "fixture-version", "config": json.loads(test.path.read_text(encoding="utf-8"))}]}
        self.client = Client

    def write(self, value):
        self.path.write_text(json.dumps(value), encoding="utf-8")

    def prepare(self):
        return config_guard.prepare(codex="fixture", codex_home=self.root, cwd=self.root,
                                    client_factory=self.client)

    def verify(self, plan):
        return config_guard.verify(plan, codex="fixture", cwd=self.root, client_factory=self.client)

    def private_root(self):
        root = self.root / "transaction"
        if os.name == "nt":
            from tests.windows_acl_fixture import private_directory
            return private_directory(root)
        root.mkdir(mode=0o700)
        return root

    def test_digest_reads_exact_binary_bytes_and_missing_parent(self):
        payload = b'key = "' + "中文".encode("utf-8") + b'"\r\n\x1a\n'
        self.path.write_bytes(payload)
        self.assertEqual(config_guard._file_digest(self.path), hashlib.sha256(payload).hexdigest())
        self.assertIsNone(config_guard._file_digest(self.root / "absent/config.toml"))

    def test_unchanged_configuration_needs_no_second_native_query(self):
        plan, snapshot = self.prepare()
        before = self.path.read_bytes()
        self.assertEqual(self.verify(plan)["status"], "preserved")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(before, self.path.read_bytes())
        self.assertEqual(snapshot["plugins"]["sulde@sulde-local"], POLICY)
        self.assertNotIn("approve", json.dumps(plan))

    def test_enabled_and_unrelated_fields_can_change_without_losing_user_settings(self):
        plan, _ = self.prepare()
        self.original["plugins"]["sulde@sulde-local"]["enabled"] = True
        self.original["profile"] = "user-edit"
        self.original["plugins"]["another@market"] = {"enabled": True}
        self.write(self.original)
        before = self.path.read_bytes()
        self.assertEqual(self.verify(plan)["status"], "preserved")
        self.assertEqual(before, self.path.read_bytes())

    def test_nested_policy_loss_is_typed_without_values_or_paths(self):
        plan, _ = self.prepare()
        del self.original["plugins"]["sulde@sulde-local"]["mcp_servers"]
        self.write(self.original)
        before = self.path.read_bytes()
        with self.assertRaises(config_guard.ConfigurationError) as raised:
            self.verify(plan)
        error = raised.exception
        self.assertEqual(error.reason_code, "plugin_configuration_continuity_changed")
        self.assertNotEqual(error.configuration_continuity["expected_sha256"],
                            error.configuration_continuity["observed_sha256"])
        self.assertNotIn(str(self.root), str(error))
        self.assertNotIn("approve", str(error))
        self.assertNotIn("retained", str(error))
        self.assertIn("no automatic configuration overwrite", str(error))
        self.assertEqual(before, self.path.read_bytes())

    def test_absent_config_is_empty_not_native_read_dependency(self):
        self.path.unlink()
        plan, snapshot = self.prepare()
        self.assertEqual(snapshot["plugins"], {})
        self.assertEqual(self.verify(plan)["status"], "preserved")
        self.assertEqual(self.calls, [])
        self.write({"plugins": {"sulde@sulde-local": {"enabled": True}}})
        self.assertEqual(self.verify(plan)["status"], "preserved")

    def test_symlink_and_concurrent_read_drift_are_unavailable(self):
        target = self.root / "other.toml"
        self.path.rename(target)
        self.path.symlink_to(target)
        with self.assertRaises(config_guard.ConfigurationError):
            self.prepare()
        self.path.unlink()
        target.rename(self.path)
        original_call = self.client.call
        def drifting_call(client, method, params):
            result = original_call(client, method, params)
            self.original["profile"] = "concurrent"
            self.write(self.original)
            return result
        with mock.patch.object(self.client, "call", drifting_call):
            with self.assertRaisesRegex(config_guard.ConfigurationError, "changed_during_read"):
                self.prepare()

    def test_private_prestate_is_bound_and_never_added_to_descriptor(self):
        plan, snapshot = self.prepare()
        root = self.private_root()
        transaction = SimpleNamespace(descriptor={"expected_postconditions": {"plugin_configuration": plan}},
                                      transaction_root=root, stage="prepared")
        config_guard.retain_prestate(transaction, snapshot)
        path = root / config_guard.PRIVATE_FILE
        if os.name != "nt":
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        else:
            # Native DACL + retained-handle validation, not emulated mode bits.
            self.assertEqual(config_guard._file_digest(path, private=True), plan["snapshot_sha256"])
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), snapshot)
        self.assertNotIn("mcp_servers", json.dumps(transaction.descriptor))
        with self.assertRaises(FileExistsError):
            config_guard.retain_prestate(transaction, snapshot)
        path.write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(config_guard.ConfigurationError, "prestate_invalid"):
            config_guard.verify_prestate(transaction)

    def test_invalid_plan_has_typed_safe_failure(self):
        plan, _ = self.prepare()
        plan["config_file"] = {"invalid": "do-not-log"}
        with self.assertRaises(config_guard.ConfigurationError) as raised:
            self.verify(plan)
        self.assertEqual(raised.exception.reason_code, "plugin_configuration_plan_invalid")
        self.assertNotIn("do-not-log", str(raised.exception))

    def test_missing_prestate_requires_no_forward_journal_history(self):
        plan, _ = self.prepare()
        root = self.private_root()
        reader = mock.Mock(return_value=[])
        transaction = SimpleNamespace(descriptor={"expected_postconditions": {"plugin_configuration": plan}},
                                      transaction_root=root, stage=None, read_records=reader)
        for stages in ([], ["rollback_started"], ["rollback_started", "rolled_back"],
                       ["rollback_started", "rolled_back", "cleanup_complete"]):
            with self.subTest(stages=stages):
                reader.return_value = [{"stage": stage} for stage in stages]
                config_guard.verify_prestate(transaction)
        for stages in (["prepared"], ["registry_add_started"], ["committed"],
                       ["prepared", "rollback_started", "rolled_back"]):
            with self.subTest(stages=stages):
                reader.return_value = [{"stage": stage} for stage in stages]
                with self.assertRaisesRegex(config_guard.ConfigurationError, "prestate_invalid"):
                    config_guard.verify_prestate(transaction)
        from install_transaction_journal import JournalError
        reader.side_effect = JournalError("invalid history")
        with self.assertRaisesRegex(config_guard.ConfigurationError, "prestate_invalid"):
            config_guard.verify_prestate(transaction)

    @unittest.skipUnless(os.name == "nt", "Windows private recovery evidence DACL")
    def test_windows_prestate_rejects_broad_acl_without_repair(self):
        from tests.windows_acl_fixture import set_dacl
        from windows_secure_store import current_sid
        plan, snapshot = self.prepare()
        transaction = SimpleNamespace(descriptor={"expected_postconditions": {"plugin_configuration": plan}},
                                      transaction_root=self.private_root(), stage="prepared")
        config_guard.retain_prestate(transaction, snapshot)
        path = transaction.transaction_root / config_guard.PRIVATE_FILE
        set_dacl(path, f"D:P(A;;FA;;;{current_sid()})(A;;FR;;;WD)")
        original = path.read_bytes()
        for _ in range(2):
            with self.assertRaisesRegex(config_guard.ConfigurationError, "prestate_invalid"):
                config_guard.verify_prestate(transaction)
        self.assertEqual(path.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
