"""Native stdin/argv seam, pinned completion consumer and explicit failures."""
import hashlib
from contextlib import redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import uuid
import zipfile

try:
    import tomllib
except ImportError:
    from pip._vendor import tomli as tomllib

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/release/windows_notify.py"
spec = importlib.util.spec_from_file_location("windows_notify", SCRIPT)
notify = importlib.util.module_from_spec(spec)
spec.loader.exec_module(notify)


def callback(path, source):
    """Reuse pip's bundled PE launcher; no compiler/download/provider required."""
    import pip._vendor.distlib as distlib
    stub = Path(distlib.__file__).parent / ("t64.exe" if sys.maxsize > 2**32 else "t32.exe")
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("__main__.py", source)
    path.write_bytes(stub.read_bytes() + b"#!" + sys.executable.encode() + b"\n" + archive.getvalue())
    return hashlib.sha256(path.read_bytes()).hexdigest()


class NotificationInputTests(unittest.TestCase):
    def test_installer_parser_keeps_unicode_and_invalid_input_explicit(self):
        spec = importlib.util.spec_from_file_location("notify_parser_test", SCRIPT.with_name("install_windows_notify.py"))
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        self.assertEqual(installer._toml_loads('name = "中文"\nenabled = true\n'),
                         {"name": "中文", "enabled": True})
        with self.assertRaises(ValueError):
            installer._toml_loads('notify = ["unterminated"')
        original = __import__
        def unavailable(name, *args, **kwargs):
            if name in {"tomllib", "pip._vendor"}:
                raise ModuleNotFoundError(name)
            return original(name, *args, **kwargs)
        with mock.patch("builtins.__import__", side_effect=unavailable):
            with self.assertRaisesRegex(RuntimeError, "toml_parser_unavailable"):
                installer._toml_loads('name = "untouched"')

    def test_installer_help_loads_on_supported_python(self):
        done = subprocess.run([sys.executable, "-B", str(SCRIPT.with_name("install_windows_notify.py")), "--help"],
                              capture_output=True, timeout=10)
        self.assertEqual(done.returncode, 0, done.stderr.decode("utf-8", errors="replace"))
        self.assertIn(b"--apply", done.stdout)
        self.assertIn(b"--restore", done.stdout)

    def payload(self, **changes):
        value = {"hook_event_name": "Stop", "session_id": str(uuid.uuid4()),
                 "turn_id": str(uuid.uuid4()), "cwd": str(ROOT),
                 "last_assistant_message": "not a callback argument"}
        value.update(changes)
        return value

    def test_only_completion_identifiers_and_cwd_are_forwarded(self):
        value = self.payload(last_assistant_message="private " * 40000)
        result = notify.completion(json.dumps(value).encode())
        self.assertEqual(result, {"type": "agent-turn-complete", "thread-id": value["session_id"],
            "turn-id": value["turn_id"], "cwd": value["cwd"]})

    def test_bridge_has_stable_lf_bytes_on_windows_git_checkout(self):
        attribute = subprocess.run(["git", "-C", str(ROOT), "check-attr", "eol", "--",
            "scripts/release/windows_notify.py"], capture_output=True, text=True, check=True, encoding="utf-8", errors="replace")
        self.assertEqual(attribute.stdout.strip(), "scripts/release/windows_notify.py: eol: lf")
        self.assertNotIn(b"\r\n", SCRIPT.read_bytes())

    def test_bad_json_event_ids_and_size_are_explicit_errors(self):
        for raw in (b"invalid", b"[]", json.dumps(self.payload(hook_event_name="PreToolUse")).encode(),
                    json.dumps(self.payload(session_id="")).encode(),
                    json.dumps(self.payload(turn_id="bad\nturn")).encode(),
                    json.dumps(self.payload(cwd=None)).encode(), b" "*(notify.MAX_INPUT+1)):
            with self.subTest(size=len(raw)), self.assertRaises(notify.NotifyError):
                notify.completion(raw)


@unittest.skipUnless(os.name == "nt", "Windows process creation semantics")
class WindowsNotificationTests(NotificationInputTests):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="notify-bridge-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.program = self.root / "fixture.exe"
        self.marker = self.root / "callback.json"
        self.receipt = self.root / "receipt.json"
        source = "import json,os,sys\nfrom pathlib import Path\nPath(os.environ['NOTIFY_FIXTURE_CAPTURE']).write_text(json.dumps(sys.argv[1:]),encoding='utf-8')\n"
        self.digest = callback(self.program, source)
        self.enterContext(mock.patch.dict(os.environ, {"NOTIFY_FIXTURE_CAPTURE": str(self.marker),
                                                      "PYTHONDONTWRITEBYTECODE": "1"}))

    def run_bridge(self, value, *, python=None, digest=None):
        return subprocess.run([str(python or sys.executable), "-I", "-S", "-B", str(SCRIPT),
            "--program", str(self.program), "--sha256", digest or self.digest,
            "--receipt", str(self.receipt)], input=json.dumps(value, ensure_ascii=False).encode(),
            capture_output=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)

    def test_same_long_payload_fails_legacy_argv_and_passes_stdin_entry(self):
        value = self.payload(last_assistant_message="长消息🧪" * 20000)
        small = json.dumps(self.payload())
        subprocess.run([str(self.program), small], check=True, creationflags=subprocess.CREATE_NO_WINDOW)
        self.marker.unlink()
        with self.assertRaises(OSError) as blocked:
            subprocess.run([str(self.program), json.dumps(value, ensure_ascii=False)],
                           check=True, creationflags=subprocess.CREATE_NO_WINDOW)
        self.assertEqual(blocked.exception.winerror, 206)
        self.assertFalse(self.marker.exists(), "receiver must not have started")
        done = self.run_bridge(value)
        self.assertEqual(done.returncode, 0, done.stderr.decode())
        self.assertEqual(json.loads(done.stdout), {})
        argv = json.loads(self.marker.read_text(encoding="utf-8"))
        self.assertEqual(argv[:3], ["turn-ended", "--previous-notify", "[]"])
        self.assertEqual(json.loads(argv[3])["thread-id"], value["session_id"])
        self.assertEqual(json.loads(argv[3])["turn-id"], value["turn_id"])
        self.assertNotIn("长消息", argv[3])
        saved = json.loads(self.receipt.read_text())
        self.assertEqual(saved["input_bytes"], len(json.dumps(value, ensure_ascii=False).encode()))
        self.assertLess(saved["command_utf16_units"], 30000)
        self.assertNotIn("长消息", self.receipt.read_text())

    def test_pythonw_has_live_pipes_and_returns_a_valid_stop_result(self):
        for pythonw in {Path(sys.executable).with_name("pythonw.exe"), Path(sys.base_prefix)/"pythonw.exe"}:
            with self.subTest(python=str(pythonw)):
                done = self.run_bridge(self.payload(), python=pythonw)
                self.assertEqual(done.returncode, 0, done.stderr.decode())
                self.assertEqual(json.loads(done.stdout), {})
                self.assertTrue(self.marker.exists())

    def test_program_drift_and_callback_exit_are_not_silent_success(self):
        done = self.run_bridge(self.payload(), digest="0"*64)
        self.assertEqual(done.returncode, 1)
        self.assertIn(b"program_identity_changed", done.stderr)
        self.assertFalse(self.marker.exists())
        self.digest = callback(self.program, "raise SystemExit(7)\n")
        done = self.run_bridge(self.payload())
        self.assertEqual(done.returncode, 1)
        self.assertIn(b"callback_exit_7", done.stderr)
        self.assertEqual(json.loads(self.receipt.read_text())["status"], "failed")

    def test_callback_timeout_is_an_explicit_failure(self):
        self.digest = callback(self.program, "import time\ntime.sleep(2)\n")
        with self.assertRaisesRegex(notify.NotifyError, "callback_timeout"):
            notify.dispatch(json.dumps(self.payload()).encode(), self.program, self.digest, timeout=.05)


@unittest.skipUnless(os.name == "nt", "Windows notification installer")
class NotificationInstallerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(SCRIPT.parent))
        spec = importlib.util.spec_from_file_location("install_windows_notify", SCRIPT.with_name("install_windows_notify.py"))
        cls.installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.installer)

    def test_native_write_uses_the_verified_version_not_a_fresh_one(self):
        client = mock.Mock()
        client.call.return_value = {"status": "ok"}
        edits = [{"keyPath": "notify", "value": [], "mergeStrategy": "replace"}]
        self.installer.write(client, Path('C' ':/owned'), edits, version="verified-before", reload=True)
        client.call.assert_called_once_with("config/batchWrite", {
            "filePath": str(Path('C' ':/owned/config.toml')), "expectedVersion": "verified-before",
            "edits": edits, "reloadUserConfig": True})

    def test_native_write_failure_is_not_retried(self):
        client = mock.Mock()
        client.call.side_effect = RuntimeError("version changed")
        with self.assertRaisesRegex(RuntimeError, "version changed"):
            self.installer.write(client, Path('C' ':/owned'), [], version="old", reload=False)
        self.assertEqual(client.call.call_count, 1)

    def test_projection_preserves_model_other_stop_hooks_and_trust(self):
        group = {"hooks": [{"type": "command", "command": "owned"}]}
        other = {"hooks": [{"type": "command", "command": "other"}]}
        original = {"notify": ["old"], "model_reasoning_effort": "max", "hooks": {
            "Stop": [other], "state": {"other-key": {"enabled": False}}}}
        updated = json.loads(json.dumps(original))
        updated["notify"] = []
        updated["hooks"]["Stop"].append(group)
        updated["hooks"]["state"]["owned-key"] = {"trusted_hash": "sha256:owned"}
        project = lambda value: self.installer.protected(value, group=group, key="owned-key")
        self.assertEqual(project(original), project(updated))
        updated["model_reasoning_effort"] = "xhigh"
        self.assertNotEqual(project(original), project(updated))
        updated["model_reasoning_effort"] = "max"
        updated["hooks"]["state"]["other-key"]["enabled"] = True
        self.assertNotEqual(project(original), project(updated))


@unittest.skipUnless(os.name == "nt", "Windows existing-notifier maintenance")
class NotificationMaintenanceTests(NotificationInstallerTests):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="notify-upgrade-")
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.directory = self.home/"hooks"
        self.directory.mkdir()
        self.source = SCRIPT.read_bytes()
        digest = hashlib.sha256(self.source).hexdigest()
        self.bridge = self.directory/f"computer-use-notify-{digest[:12]}.py"
        self.bridge.write_bytes(self.source)
        self.receipt = self.bridge.with_suffix(".last.json")
        self.program = self.home/"codex-computer-use.exe"
        self.program.write_bytes(b"identity fixture, never executed by these RPC tests")
        self.digest = hashlib.sha256(self.program.read_bytes()).hexdigest()
        self.python = Path(sys.base_prefix)/"pythonw.exe"
        self.argv = [str(self.python), "-I", "-S", "-B", str(self.bridge), "--program", str(self.program),
                     "--sha256", self.digest, "--receipt", str(self.receipt)]
        self.command = subprocess.list2cmdline(self.argv)
        self.legacy = [str(self.program), "turn-ended", "--previous-notify", "[]"]
        self.config = self.home/"config.toml"
        self.key = str(self.config)+":stop:0:0"
        self.hook = {"key": self.key, "eventName": "stop", "source": "user", "enabled": True,
                     "trustStatus": "trusted", "currentHash": "sha256:"+"a"*64, "command": self.command,
                     "sourcePath": str(self.config), "handlerType": "command"}
        self.other = {"key": "sulde:stop", "eventName": "stop", "source": "plugin", "enabled": True,
                      "trustStatus": "modified", "currentHash": "sha256:"+"b"*64}
        self.rows = [self.hook, self.other]
        self.original = ('notify = '+json.dumps(self.legacy)+'\nmodel_reasoning_effort = "max"\n'
            '[features]\nhooks = true\n[[hooks.Stop]]\n[[hooks.Stop.hooks]]\ntype = "command"\ncommand = '
            +json.dumps(self.command)+'\ntimeout = 10\nstatusMessage = "Completing Computer Use notification"\n'
            +'[hooks.state.'+json.dumps(self.key)+']\ntrusted_hash = '+json.dumps(self.hook["currentHash"])+'\n')
        self.config.write_text(self.original, encoding="utf-8")
        self.calls, self.fault = [], None
        self.effective_override = None
        self.verify = mock.Mock()

    def call(self, method, params):
        self.calls.append((method, params))
        if method == "thread/loaded/list":
            return {"data": ["current"], "nextCursor": None}
        if method == "config/read":
            effective = self.effective_override or tomllib.loads(self.config.read_text(encoding="utf-8")).get("notify")
            return {"config": {"features": {"hooks": True}, "notify": effective}, "layers": [{"name": {
                "type": "user", "file": str(self.config)},
                "version": hashlib.sha256(self.config.read_bytes()).hexdigest()}]}
        if method == "hooks/list":
            return {"data": [{"cwd": str(self.home), "errors": [], "hooks": self.rows}]}
        if method == "config/batchWrite":
            self.assertEqual(params["expectedVersion"], hashlib.sha256(self.config.read_bytes()).hexdigest())
            self.assertEqual(len(params["edits"]), 1, "maintenance must never write trust or unrelated keys")
            edit = params["edits"][0]
            self.assertEqual(edit["keyPath"], "notify")
            self.assertTrue(params["reloadUserConfig"])
            if self.fault == "CAS":
                raise RuntimeError("native version conflict")
            raw = self.config.read_text(encoding="utf-8")
            self.config.write_text('notify = '+json.dumps(edit["value"])+"\n"+raw.split("\n", 1)[1], encoding="utf-8")
            if self.fault == "timeout_after_write":
                raise TimeoutError("unknown reload outcome")
            if self.fault == "other_change":
                self.config.write_text(self.config.read_text(encoding="utf-8").replace('"max"', '"xhigh"'), encoding="utf-8")
            if self.fault == "helper_after_write":
                self.program.write_bytes(b"changed during native write")
            return {"status": "ok"}
        raise AssertionError("unexpected RPC "+method)

    def maintain(self):
        return self.installer.maintain(self, home=self.home, cwd=self.home, verify_identity=self.verify)

    def writes(self):
        return [params for method, params in self.calls if method == "config/batchWrite"]

    def test_upgrade_repairs_only_the_reintroduced_legacy_notify_and_is_idempotent(self):
        result = self.maintain()
        self.assertEqual(result["status"], "repaired_native_readback_verified")
        self.assertEqual(result["trust_writes"], 0)
        self.assertEqual(tomllib.loads(self.config.read_text())["notify"], [])
        self.assertEqual(tomllib.loads(self.config.read_text())["model_reasoning_effort"], "max")
        self.assertEqual(Path(result["backup"], "before.toml").read_text(), self.original)
        self.assertEqual(self.maintain()["status"], "preserved")
        self.assertEqual(len(self.writes()), 1)
        self.assertEqual(self.other["trustStatus"], "modified")

    def test_custom_notify_disabled_untrusted_duplicate_and_changed_files_do_not_write(self):
        for fault in ("custom", "disabled", "untrusted", "duplicate", "bridge", "program"):
            with self.subTest(fault=fault):
                self.config.write_text(self.original, encoding="utf-8")
                self.rows = [dict(self.hook), dict(self.other)]
                self.bridge.write_bytes(self.source)
                self.program.write_bytes(b"identity fixture, never executed by these RPC tests")
                if fault == "custom":
                    self.config.write_text(self.original.replace(json.dumps(self.legacy), '["custom"]'), encoding="utf-8")
                elif fault == "disabled": self.rows[0]["enabled"] = False
                elif fault == "untrusted": self.rows[0]["trustStatus"] = "modified"
                elif fault == "duplicate": self.rows.append(dict(self.rows[0]))
                elif fault == "bridge": self.bridge.write_bytes(self.source+b"\n# changed\n")
                elif fault == "program": self.program.write_bytes(b"changed")
                before = self.config.read_bytes()
                result = self.maintain()
                self.assertEqual(result["status"], "review_required")
                self.assertEqual(self.config.read_bytes(), before)
                self.assertEqual(self.writes(), [])

    def test_first_install_does_not_register_or_trust_a_notification_hook(self):
        self.config.write_text('notify = '+json.dumps(self.legacy)+'\n[features]\nhooks=true\n', encoding="utf-8")
        self.rows = [self.other]
        self.assertEqual(self.maintain()["status"], "not_managed")
        self.assertEqual(self.writes(), [])

    def test_effective_profile_notification_override_is_preserved(self):
        self.effective_override = ["custom-profile-notifier"]
        result = self.maintain()
        self.assertEqual(result["status"], "review_required")
        self.assertEqual(result["reason"], "effective_notification_override_preserved")
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.config.read_text(), self.original)

    def test_cas_and_postwrite_timeout_are_not_retried(self):
        for fault in ("CAS", "timeout_after_write"):
            with self.subTest(fault=fault):
                self.config.write_text(self.original, encoding="utf-8")
                self.calls.clear(); self.fault = fault
                result = self.maintain()
                self.assertEqual(result["status"], "repair_unconfirmed")
                self.assertFalse(result["automatic_retry"])
                self.assertIsNone(result["config_edits"])
                self.assertEqual(len(self.writes()), 1)
                self.assertTrue(Path(result["backup"], "installation.json").is_file())

    def test_unrelated_concurrent_change_is_retained_and_reported(self):
        self.fault = "other_change"
        self.assertEqual(self.maintain()["status"], "repair_unconfirmed")
        self.assertEqual(tomllib.loads(self.config.read_text())["model_reasoning_effort"], "xhigh")
        self.assertEqual(len(self.writes()), 1)

    def test_helper_change_during_write_never_reports_a_verified_repair(self):
        self.fault = "helper_after_write"
        result = self.maintain()
        self.assertEqual(result["status"], "repair_unconfirmed")
        self.assertIsNone(result["config_edits"])
        self.assertEqual(len(self.writes()), 1)
        self.assertTrue(Path(result["backup"], "before.toml").exists())

    def test_helper_change_during_hook_rpc_never_reports_preserved(self):
        self.config.write_text(self.original.replace(json.dumps(self.legacy), "[]"), encoding="utf-8")
        original = self.call
        def mutate(method, params):
            reply = original(method, params)
            if method == "hooks/list": self.program.write_bytes(b"changed during discovery")
            return reply
        with mock.patch.object(self, "call", side_effect=mutate):
            result = self.maintain()
        self.assertEqual(result["status"], "review_required")
        self.assertEqual(self.writes(), [])

    def test_repair_restore_only_notify_and_preserves_later_unrelated_settings(self):
        result = self.maintain()
        self.config.write_text(self.config.read_text(encoding="utf-8").replace('"max"', '"xhigh"'), encoding="utf-8")
        restored = self.installer.restore(self, home=self.home, cwd=self.home, backup=Path(result["backup"]))
        self.assertEqual(restored["status"], "restored_native_readback_verified")
        self.assertEqual(tomllib.loads(self.config.read_text())["notify"], self.legacy)
        self.assertEqual(tomllib.loads(self.config.read_text())["model_reasoning_effort"], "xhigh")

    def test_identity_change_before_effect_is_reported_without_a_write(self):
        self.verify.side_effect = [None, RuntimeError("host identity changed")]
        result = self.maintain()
        self.assertEqual(result["status"], "repair_unconfirmed")
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.config.read_text(), self.original)

    def test_postwrite_recording_failure_still_returns_uncertainty_without_retry(self):
        import windows_notify
        original = windows_notify.receipt
        attempts = []
        def receipt(path, value):
            attempts.append(value["stage"])
            if len(attempts) >= 3:
                raise PermissionError("recording unavailable")
            original(path, value)
        with mock.patch.object(windows_notify, "receipt", side_effect=receipt):
            result = self.maintain()
        self.assertEqual(result["status"], "repair_unconfirmed")
        self.assertEqual(result["evidence_update"], "unavailable_original_backup_retained")
        self.assertEqual(len(self.writes()), 1)
        self.assertTrue(Path(result["backup"], "before.toml").is_file())

    def test_notify_restore_does_not_overwrite_a_later_custom_chain(self):
        result = self.maintain()
        self.config.write_text(self.config.read_text(encoding="utf-8").replace("notify = []", 'notify = ["custom"]'), encoding="utf-8")
        before = self.config.read_bytes()
        count = len(self.writes())
        with self.assertRaisesRegex(RuntimeError, "restore_owned_notify_changed"):
            self.installer.restore(self, home=self.home, cwd=self.home, backup=Path(result["backup"]))
        self.assertEqual(self.config.read_bytes(), before)
        self.assertEqual(len(self.writes()), count)

    def host_boundary(self):
        pid_file = self.home/"app-server-daemon/daemon.pid"
        pid_file.parent.mkdir()
        pid_file.write_text('{"pid": 77}', encoding="utf-8")
        executable = self.home/"packages/app-server-daemon/releases/fixture/bin/codex.exe"
        executable.parent.mkdir(parents=True)
        executable.write_bytes(b"host identity fixture, never executed")
        process = mock.MagicMock()
        process.pid, process.identity = 77, {"executable": str(executable)}
        process.__enter__.return_value = process
        client = mock.MagicMock()
        client.__enter__.return_value = self
        return process, client

    def test_existing_host_wrapper_binds_peer_pid_and_closes_both_resources(self):
        process, client = self.host_boundary()
        with mock.patch("windows_host_socket.Process", return_value=process) as opened, \
             mock.patch("codex_host_client.HostClient", return_value=client) as connected:
            result = self.installer.refresh(codex_home=self.home, cwd=self.home, thread_id="current")
        self.assertEqual(result["status"], "repaired_native_readback_verified")
        self.assertTrue(result["loaded_threads_preserved"])
        opened.assert_called_once_with(77)
        connected.assert_called_once_with(str(self.home/"app-server-control/app-server-control.sock"), expected_pid=77, timeout=10)
        process.__exit__.assert_called_once()
        client.__exit__.assert_called_once()

    def test_postwrite_host_identity_failure_retains_uncertainty_and_backup(self):
        process, client = self.host_boundary()
        def verify():
            if self.writes():
                raise RuntimeError("identity changed after write")
        process.verify.side_effect = verify
        with mock.patch("windows_host_socket.Process", return_value=process), \
             mock.patch("codex_host_client.HostClient", return_value=client):
            result = self.installer.refresh(codex_home=self.home, cwd=self.home, thread_id="current")
        self.assertEqual(result["status"], "repair_unconfirmed")
        self.assertIn("backup", result)
        self.assertEqual(len(self.writes()), 1)
        process.__exit__.assert_called_once()
        client.__exit__.assert_called_once()

    def test_restore_cli_uses_custom_home_and_later_managed_host_without_granting_trust(self):
        process, client = self.host_boundary()  # fixture version, not 0.166.0
        backup = self.home/"backups/owned"
        for explicit in (False, True):
            argv = [str(SCRIPT), "--restore", str(backup)]
            if explicit: argv += ["--codex-home", str(self.home)]
            selected = str(self.home/"other") if explicit else str(self.home)
            with self.subTest(explicit=explicit), mock.patch.dict(os.environ, {"CODEX_HOME": selected}), \
                 mock.patch.object(sys, "argv", argv), redirect_stdout(io.StringIO()), \
                 mock.patch("windows_host_socket.Process", return_value=process), \
                 mock.patch("codex_host_client.HostClient", return_value=client), \
                 mock.patch.object(self.installer, "restore", return_value={"status": "restored"}) as restored, \
                 mock.patch.object(self.installer, "install") as enrolled:
                self.installer.main()
                self.assertEqual(restored.call_args.kwargs["home"], self.home)
                self.assertEqual(restored.call_args.kwargs["backup"], backup)
                enrolled.assert_not_called()
        self.assertEqual(self.writes(), [])

    def test_explicit_apply_still_rejects_an_unverified_host_version(self):
        process, client = self.host_boundary()
        with mock.patch.object(sys, "argv", [str(SCRIPT), "--apply", "--expected-program-sha256", self.digest,
                                           "--codex-home", str(self.home)]), \
             mock.patch("windows_host_socket.Process", return_value=process), \
             mock.patch("codex_host_client.HostClient", return_value=client) as connected, \
             mock.patch.object(self.installer, "install") as enrolled:
            with self.assertRaisesRegex(RuntimeError, "host_version_differs"):
                self.installer.main()
        connected.assert_not_called()
        enrolled.assert_not_called()


if __name__ == "__main__":
    unittest.main()
