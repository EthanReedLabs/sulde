"""One assertion set for old and candidate query failure handling."""
from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests import test_codex_install_inventory as inventory


SOURCE = Path(os.environ.get("SULDE_DIAGNOSTICS_SOURCE_ROOT", str(inventory.SOURCE_ROOT)))


class QueryDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        with mock.patch.object(inventory, "SOURCE_ROOT", SOURCE):
            self.installer = inventory.load_installer()
        self.temp = tempfile.TemporaryDirectory(prefix="sulde-query-diagnostics-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.row = {"pluginId": "sulde@sulde-local", "name": "sulde", "marketplaceName": "sulde-local",
                    "version": "1.2.3", "installed": True, "enabled": True,
                    "source": {"source": "local", "path": str(self.root)}}

    def runner(self, output, code=0, error=""):
        def run(command, **kwargs):
            return self.installer.CommandResult(tuple(command), code, output, error)
        return run

    def test_normal_identity_and_absence(self):
        for reader in (self.installer.current_plugin_installation, self.installer._stable_registry_installation):
            self.assertEqual(reader("codex", self.runner(json.dumps({"installed": [self.row]}))),
                             ("1.2.3", self.root))
            self.assertIsNone(reader("codex", self.runner('{"installed":[]}')))

    def test_failure_reason_survives_both_registration_consumers(self):
        cases = [
            ("", 71, "query_exit"),
            ("not JSON", 71, "query_exit"),
            ("not JSON", 0, "inventory_json_invalid"),
            ('{"installed":null}', 0, "inventory_schema_invalid"),
            (json.dumps({"installed": [None]}), 0, "inventory_schema_invalid"),
            (json.dumps({"installed": [self.row, self.row]}), 0, "inventory_ambiguous"),
            (json.dumps({"installed": [{**self.row, "version": ""}]}), 0, "inventory_identity_incomplete"),
        ]
        for output, code, reason in cases:
            for reader in (self.installer.current_plugin_installation, self.installer._stable_registry_installation):
                with self.subTest(reason=reason, reader=reader.__name__):
                    with self.assertRaises(self.installer.InstallError) as caught:
                        reader("codex", self.runner(output, code, "secret=private-only"))
                    error = caught.exception
                    self.assertEqual(getattr(error, "query_diagnostic", {}).get("reason"), reason)
                    self.assertEqual(error.query_diagnostic["returncode"], code)
                    self.assertEqual(error.query_diagnostic["stdout"], output)
                    self.assertEqual(error.query_diagnostic["stderr"], "secret=private-only")
                    self.assertIn(reason, str(error))
                    self.assertNotIn("private-only", str(error))
                    self.assertNotIn("migration_required", str(error))

    def test_wrapped_timeout_retains_partial_output(self):
        def timeout(command, **kwargs):
            try:
                raise subprocess.TimeoutExpired(command, 30, output=b"partial stdout", stderr=b"partial stderr")
            except subprocess.TimeoutExpired as original:
                raise self.installer.InstallError("command unavailable") from original
        with self.assertRaises(self.installer.InstallError) as caught:
            self.installer.current_plugin_installation("codex", timeout)
        facts = getattr(caught.exception, "query_diagnostic", {})
        self.assertEqual(facts.get("reason"), "query_timeout")
        self.assertEqual(facts["reason"], "query_timeout")
        self.assertIsNone(facts["returncode"])
        self.assertEqual(facts["stdout"], "partial stdout")
        self.assertEqual(facts["stderr"], "partial stderr")
        self.assertIsInstance(caught.exception.__cause__, self.installer.InstallError)

    def test_spawn_failure_keeps_command_and_original_cause(self):
        def unavailable(command, **kwargs):
            raise FileNotFoundError(2, "executable missing", command[0])
        with self.assertRaises(self.installer.InstallError) as caught:
            self.installer.current_plugin_installation("codex", unavailable)
        facts = getattr(caught.exception, "query_diagnostic", {})
        self.assertEqual(facts.get("reason"), "query_unavailable")
        self.assertEqual(facts["command"][-1], "codex")
        self.assertEqual(facts["error_kind"], "FileNotFoundError")
        self.assertIsNone(facts["returncode"])
        self.assertIsInstance(caught.exception.__cause__, FileNotFoundError)

    def test_cas_preflight_persists_original_private_streams_once(self):
        calls = []
        def host(command, **kwargs):
            calls.append(tuple(command))
            if command[1:] == ["plugin", "marketplace", "list"]:
                return self.installer.CommandResult(tuple(command), 0, "MARKETPLACE  ROOT\n", "")
            return self.installer.CommandResult(tuple(command), 73, "partial inventory", "secret=private-only")
        home = self.root / "kb"
        stderr = io.StringIO()
        with redirect_stderr(stderr), self.assertRaises(self.installer.InstallError) as caught:
            self.installer.deployment_cas_snapshot(home, "codex", host)
        files = list((home / "install-diagnostics").glob("*.json"))
        self.assertEqual(len(files), 1)
        raw = json.loads(files[0].read_text())
        self.assertEqual(raw["reason"], "query_exit")
        self.assertEqual(raw["returncode"], 73)
        self.assertEqual(raw["stdout"], "partial inventory")
        self.assertEqual(raw["stderr"], "secret=private-only")
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(files[0].stat().st_mode), 0o600)
        self.installer.install_issue.observe(caught.exception, kb_home=home)
        self.assertEqual(len(list((home / "install-diagnostics").glob("*.json"))), 1)
        self.assertEqual(len(calls), 2)  # no hidden retry
        self.assertNotIn("private-only", stderr.getvalue())
        database = home / "life/problems/ledger.sqlite3"
        self.assertTrue(database.is_file())
        self.assertNotIn(b"private-only", database.read_bytes())

    def test_marketplace_failure_is_not_reported_as_missing_or_corrupt_inventory(self):
        with self.assertRaises(self.installer.InstallError) as caught:
            self.installer.deployment_cas_snapshot(self.root / "kb", "codex", self.runner("out", 9, "err"))
        facts = getattr(caught.exception, "query_diagnostic", {})
        self.assertEqual(facts.get("query"), "marketplaces")
        self.assertEqual(facts["query"], "marketplaces")
        self.assertEqual(facts["returncode"], 9)
        self.assertEqual(facts["stderr"], "err")

    def test_issue_store_failure_preserves_raw_evidence_and_query_error(self):
        stderr = io.StringIO()
        with mock.patch("task_issues.record_issue", side_effect=OSError("store unavailable")), \
                redirect_stderr(stderr), self.assertRaises(self.installer.InstallError) as caught:
            self.installer.deployment_cas_snapshot(self.root / "kb", "codex", self.runner("raw", 42, "error"))
        self.assertEqual(getattr(caught.exception, "query_diagnostic", {}).get("returncode"), 42)
        files = list((self.root / "kb/install-diagnostics").glob("*.json"))
        self.assertEqual(len(files), 1)
        self.assertEqual(json.loads(files[0].read_text())["stdout"], "raw")
        self.assertIn("original_install_result_unchanged", stderr.getvalue())

    def test_diagnostic_path_failure_does_not_replace_query_failure(self):
        home = self.root / "kb"
        home.mkdir()
        target = self.root / "untouched"
        target.mkdir()
        (home / "install-diagnostics").symlink_to(target, target_is_directory=True)
        with redirect_stderr(io.StringIO()), self.assertRaises(self.installer.InstallError) as caught:
            self.installer.deployment_cas_snapshot(home, "codex", self.runner("", 42, "private"))
        self.assertEqual(getattr(caught.exception, "query_diagnostic", {}).get("returncode"), 42)
        self.assertEqual(list(target.iterdir()), [])

    def test_real_inventory_subprocess_retains_native_child_failure(self):
        executable = self.root / "native-client"
        executable.write_text("#!" + sys.executable + "\n"
            "import json,sys\nfor line in sys.stdin:\n"
            " request=json.loads(line)\n"
            " if request.get('method')=='initialize':\n"
            "  print(json.dumps({'id':request['id'],'result':{}}),flush=True)\n"
            " elif request.get('method')=='plugin/installed':\n"
            "  print('native failure evidence',file=sys.stderr,flush=True)\n"
            "  print('native diagnostic fragment',end='',flush=True)\n"
            "  raise SystemExit(37)\n")
        executable.chmod(0o700)
        with self.assertRaises(self.installer.InstallError) as caught:
            self.installer.current_plugin_installation(str(executable), self.installer.run_command)
        facts = getattr(caught.exception, "query_diagnostic", {})
        self.assertEqual(facts.get("reason"), "query_exit")
        self.assertIn('"returncode": 37', facts["stderr"])
        self.assertIn("native failure evidence", facts["stderr"])
        self.assertIn("native diagnostic fragment", facts["stderr"])

    def test_initialized_notification_failure_keeps_native_evidence(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("review_native_client", SOURCE / "scripts/release/codex_hook_trust.py")
        native = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(native)
        executable = self.root / "native-initialize-fault"
        executable.write_text("#!" + sys.executable + "\nimport json,os,sys\n"
            "request=json.loads(sys.stdin.readline())\nos.close(0)\n"
            "print('initialized notification failure evidence',file=sys.stderr,flush=True)\n"
            "print(json.dumps({'id':request['id'],'result':{}}),flush=True)\nraise SystemExit(47)\n")
        executable.chmod(0o700)
        send = native.NativeClient.send
        def after_child_exit(client, value):
            if value.get("method") == "initialized":
                client.process.wait(timeout=2)  # synchronize the external failure, not the diagnostic
            return send(client, value)
        with mock.patch.object(native.NativeClient, "send", after_child_exit):
            with self.assertRaises(OSError) as caught:
                native.NativeClient(str(executable), timeout=2)
        facts = getattr(caught.exception, "native_process", {})
        self.assertEqual(facts.get("returncode"), 47)
        self.assertIn("initialized notification failure evidence", facts["stderr_tail"])
        self.assertEqual(facts["method"], "initialized")
        with self.assertRaises(self.installer.InstallError) as outer:
            self.installer.current_plugin_installation(str(executable), self.installer.run_command)
        stderr = outer.exception.query_diagnostic["stderr"]
        self.assertIn("initialized notification failure evidence", stderr)
        self.assertIn('"method": "initialized"', stderr)

    def test_empty_installation_gate_does_not_relabel_marketplace_failure(self):
        class ReachedEnvironment(Exception):
            pass
        def host(code):
            def run(command, **kwargs):
                if command[1:] == ["plugin", "marketplace", "list"]:
                    return self.installer.CommandResult(tuple(command), code, "MARKETPLACE  ROOT\n", "marketplace evidence")
                return self.installer.CommandResult(tuple(command), 0, '{"installed":[]}', "")
            return run
        artifact, home = self.root / "artifact", self.root / "kb"
        with mock.patch.object(self.installer, "_canonical_cache_root", return_value=self.root / "cache"), \
                mock.patch.object(self.installer, "default_codex_home", return_value=self.root / "codex"), \
                mock.patch.object(self.installer, "launcher_home", return_value=self.root / "launchers"), \
                mock.patch.object(self.installer, "_codex_host_preflight", return_value={}), \
                mock.patch.object(self.installer, "invoking_environment", side_effect=ReachedEnvironment):
            self.assertEqual(self.installer._stable_entry_migration_gate(artifact / "plugins/sulde", home,
                "codex", host(0), platform="posix")["status"], "fresh_install")
            with self.assertRaises(ReachedEnvironment):
                self.installer.install(artifact=artifact, kb_home=home, codex="codex", platform="posix", runner=host(0))
            with redirect_stderr(io.StringIO()), self.assertRaises(self.installer.InstallError) as caught:
                self.installer.install(artifact=artifact, kb_home=home, codex="codex", platform="posix", runner=host(71))
        self.assertNotIn("migration_required", str(caught.exception))
        self.assertEqual(getattr(caught.exception, "query_diagnostic", {}).get("returncode"), 71)
        self.assertEqual(len(list((home / "install-diagnostics").glob("*.json"))), 1)

    def test_locked_pretransaction_queries_are_observed_before_snapshot(self):
        class ReachedSnapshot(Exception):
            pass
        def host(query, code):
            def run(command, **kwargs):
                marketplace = command[1:] == ["plugin", "marketplace", "list"]
                return self.installer.CommandResult(tuple(command), code if marketplace == (query == "marketplaces") else 0,
                    "MARKETPLACE  ROOT\n" if marketplace else '{"installed":[]}', "raw failure")
            return run
        with mock.patch.object(self.installer, "_stable_entry_migration_gate", return_value={"status": "fresh_install"}), \
                mock.patch.object(self.installer, "_observe_peer_session_safety", return_value={}), \
                mock.patch.object(self.installer, "_previous_install_paths", side_effect=ReachedSnapshot):
            def call(home, runner):
                return self.installer._install_locked(artifact=self.root / "artifact", kb_home=home,
                    codex="codex", platform="posix", actor_preflight={}, host_preflight={},
                    deployment_lock_token="not-used-before-transaction", runner=runner)
            with self.assertRaises(ReachedSnapshot):
                call(self.root / "normal", host("marketplaces", 0))
            for query in ("marketplaces", "installed_inventory"):
                home = self.root / query
                with redirect_stderr(io.StringIO()), self.assertRaises(self.installer.InstallError) as caught:
                    call(home, host(query, 72))
                self.assertEqual(getattr(caught.exception, "query_diagnostic", {}).get("returncode"), 72)
                self.assertEqual(len(list((home / "install-diagnostics").glob("*.json"))), 1)


@unittest.skipIf(os.name == "nt", "POSIX installer fixture")
class QueryEntryTests(unittest.TestCase):
    def test_actual_installer_preflight_records_query_failure_without_activation(self):
        with mock.patch.object(inventory.fixture, "ROOT", SOURCE), \
                mock.patch.object(inventory.fixture, "INSTALLER", SOURCE / "scripts/release/install_codex_plugin.py"), \
                mock.patch.object(inventory.fixture, "STAGER", SOURCE / "scripts/release/stage_plugin.py"), \
                inventory.policy_fixture() as configured:
            before = configured.config.read_bytes()
            code = configured.fake.read_text()
            needle = 'elif method == "plugin/installed":'
            self.assertEqual(code.count(needle), 1)
            code = code.replace(needle, needle + "\n            print('native inventory fault',file=sys.stderr,flush=True)\n            raise SystemExit(38)")
            configured.fake.write_text(code)
            result = configured.run_installer()
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("query_exit", result.stderr)
            self.assertNotIn("migration_required", result.stderr)
            self.assertEqual(configured.config.read_bytes(), before)
            self.assertFalse((configured.kb_home / ".install-recovery/active.json").exists())
            records = list((configured.kb_home / "install-diagnostics").glob("*.json"))
            self.assertEqual(len(records), 1)
            facts = json.loads(records[0].read_text())
            self.assertEqual(facts["returncode"], 1)
            self.assertIn('"returncode": 38', facts["stderr"])
            self.assertIn("native inventory fault", facts["stderr"])
            self.assertFalse(configured.state.exists())


if __name__ == "__main__":
    unittest.main()
