"""Real fixture callbacks with substituted native/configuration boundaries."""
from contextlib import contextmanager
import copy
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/release"))
import native_advisory_canary as native


class ConfigBoundary:
    def __init__(self, host):
        self.host = host
        self.path = Path(host.environment["CODEX_HOME"]) / "config.toml"
        self.raw = {"marketplaces": {"source": "old"}}
        self.version = 1
        self.writes = 0
        self.fault = None

    def call(self, method, params):
        if method == "initialize":
            return {}
        if method == "config/read":
            return {"layers": [{"name": {"type": "user", "file": str(self.path)},
                "version": str(self.version), "config": copy.deepcopy(self.raw)}]}
        if method == "config/batchWrite":
            if "expectedVersion" in params and params["expectedVersion"] != str(self.version):
                raise native.NativeCanaryError("native CAS conflict")
            self.writes += 1
            for edit in params["edits"]:
                import re
                tokens = [json.loads(x) if x.startswith('"') else x for x in
                          re.findall(r'"(?:[^"\\]|\\.)*"|[^.]+', edit["keyPath"])]
                parent = self.raw
                for key in tokens[:-1]:
                    parent = parent.setdefault(key, {})
                if edit["value"] is None:
                    parent.pop(tokens[-1], None)
                else:
                    value = edit["value"]
                    if tokens[-1] == "trusted_hash" and "/" in value:
                        value, parent["trusted_content_hash"] = value.split("/")
                    parent[tokens[-1]] = value
            self.version += 1
            self.path.write_text(json.dumps(self.raw))
            if self.fault == "lost-ack":
                self.fault = None
                raise native.NativeCanaryError("native acknowledgement lost")
            return {"status": "ok", "filePath": str(self.path), "version": str(self.version)}
        if method == "hooks/list":
            hooks = [{"key": "fixture-" + event, "eventName": event,
                "pluginId": native.FIXED_PLUGIN, "enabled": True, "currentHash": "sha256:" + "a" * 64,
                "sourcePath": str(Path(self.host.environment["CODEX_HOME"]) / "plugins/cache/hooks/hooks.json"),
                "trustStatus": "trusted"} for event in
                ("preToolUse", "permissionRequest", "postToolUse", "sessionStart", "userPromptSubmit", "stop")]
            return {"data": [{"hooks": hooks}]}
        if method == "thread/start":
            return {"thread": {"id": "fixture-session"}, "sandbox": {}}
        raise AssertionError(method)


class NativeCanaryTurnTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve() / "isolated"
        self.env = {"SULDE_HOME": str(root / "sulde-home"), "CODEX_HOME": str(root / "codex-home")}
        for value in self.env.values():
            Path(value).mkdir(parents=True)
        self.workspace = root / "workspace"
        self.workspace.mkdir()

    def host(self):
        return native.NativeCanary("fixture-codex", self.workspace, self.env, externally_isolated=True)

    def start(self, host, boundary):
        from contextlib import ExitStack
        stack = ExitStack()
        self.addCleanup(stack.close)
        server = mock.MagicMock(server_port=12345)
        stack.enter_context(mock.patch.object(native.http.server, "ThreadingHTTPServer", return_value=server))
        threads = stack.enter_context(mock.patch.object(native.threading, "Thread"))
        threads.return_value.ident = None
        stack.enter_context(mock.patch.object(native, "start_fixture_process", return_value=mock.MagicMock()))
        stack.enter_context(mock.patch.object(native, "finish_fixture_process_group"))
        stack.enter_context(mock.patch.object(host, "rpc", side_effect=boundary.call))
        return host.start()

    def test_normal_start_and_cleanup_control(self):
        host = self.host()
        boundary = ConfigBoundary(host)
        boundary.path.write_text('# original fixture config\n')
        with self.start(host, boundary):
            self.assertEqual(host.session, "fixture-session")

    def test_cleanup_preserves_an_intentional_marketplace_change(self):
        host = self.host()
        boundary = ConfigBoundary(host)
        boundary.path.write_text('# original fixture config\n')
        with self.start(host, boundary):
            boundary.raw["marketplaces"]["source"] = "new"
            boundary.version += 1
            boundary.path.write_text(json.dumps(boundary.raw))
        self.assertIn('"source": "new"', boundary.path.read_text())

    def test_missing_file_is_removed_only_without_unrelated_content(self):
        for unrelated in (False, True):
            host = self.host()
            boundary = ConfigBoundary(host)
            boundary.raw = {}
            boundary.path.unlink(missing_ok=True)
            with self.start(host, boundary):
                if unrelated:
                    boundary.raw["marketplaces"] = {"source": "new"}
                    boundary.version += 1
            if unrelated:
                self.assertEqual(json.loads(boundary.path.read_text()), {"marketplaces": {"source": "new"}})
            else:
                self.assertFalse(boundary.path.exists())

    def test_lost_ack_is_unknown_and_never_compensated(self):
        host = self.host()
        boundary = ConfigBoundary(host)
        boundary.fault = "lost-ack"
        with self.assertRaisesRegex(native.NativeCanaryError, "acknowledgement lost") as raised:
            with self.start(host, boundary):
                self.fail("unacknowledged setup cannot yield")
        self.assertEqual(boundary.writes, 1)
        self.assertIn("ownership unknown", str(raised.exception.cleanup_errors))

    def test_conflicting_owned_value_is_preserved(self):
        host = self.host()
        boundary = ConfigBoundary(host)
        with self.assertRaisesRegex(native.NativeCanaryError, "recovery conflict"):
            with self.start(host, boundary):
                boundary.raw["projects"][str(self.workspace)]["trust_level"] = "untrusted"
                boundary.version += 1
        self.assertEqual(boundary.raw["projects"][str(self.workspace)]["trust_level"], "untrusted")
        self.assertEqual(boundary.writes, 1)

    def test_disabling_approval_never_writes_hook_trust(self):
        host = self.host()
        host.approve_hooks = False
        boundary = ConfigBoundary(host)
        with self.start(host, boundary):
            self.assertNotIn("hooks", boundary.raw)
        self.assertNotIn("hooks", boundary.raw)

    def test_reentrant_sequence_rejection_does_not_change_owner_state(self):
        host = self.host()
        host.deadline = time.monotonic() + 90
        with host.provider_sequence(["first"]):
            before = (host.commands, host.last_call_ids, host._provider_index, host.deadline)
            with self.assertRaisesRegex(native.NativeCanaryError, "concurrent"):
                host.execute(["must-not-replace-owner"])
            self.assertEqual((host.commands, host.last_call_ids, host._provider_index, host.deadline), before)
            self.assertFalse(host._closing)
            host.calls.extend(["tool", "done"])

    def test_execute_returns_only_current_turn_and_preserves_deadline(self):
        host = self.host()
        host.session = "fixture-session"
        host.deadline = time.monotonic() + 90
        deadline = host.deadline
        pending = []

        def send(value):
            if value["method"] != "turn/start":
                raise AssertionError(value)
            pending.extend([
                {"id": value["id"], "result": {"turn": {"id": str(value["id"])}}},
                {"method": "item/completed", "params": {"item": {"type": "commandExecution", "exitCode": value["id"]}}},
                {"method": "turn/completed", "params": {"threadId": host.session,
                    "turn": {"id": str(value["id"]), "status": "completed"}}}])
            host.calls.extend(["tool", "done"])

        host.send = send
        for identifier in (1, 2):
            for item in pending:
                host.messages.put(item)
            pending.clear()
            # Queue responses at the actual outgoing RPC boundary.
            def enqueue(value):
                send(value)
                for event in pending:
                    host.messages.put(event)
                pending.clear()
            host.send = enqueue
            self.assertEqual(host.execute(["same command"])[0]["exitCode"], identifier)
            self.assertEqual(host.last_call_ids, (f"candidate_native_{identifier - 1}",))
            self.assertEqual(len(host.last_notifications), 2)
            self.assertEqual(host.deadline, deadline)


@unittest.skipUnless(os.environ.get("CODEX_NATIVE_FIXTURE") == "1", "explicit isolated native fixture check")
class NativeCanaryConfigurationTests(unittest.TestCase):
    @contextmanager
    def configuration(self, *, absent=False, approve_hooks=True):
        from codex_hook_trust import NativeClient
        with tempfile.TemporaryDirectory(prefix="native-config-owned-") as temporary:
            root = Path(temporary).resolve() / "isolated"
            env = {key: value for key, value in os.environ.items() if key in ("PATH", "LANG")}
            env.update(HOME=str(root / "home"), CODEX_HOME=str(root / "codex-home"),
                       SULDE_HOME=str(root / "sulde-home"))
            for value in (env["HOME"], env["CODEX_HOME"], env["SULDE_HOME"]):
                Path(value).mkdir(parents=True)
            workspace = root / "workspace"
            workspace.mkdir()
            config = Path(env["CODEX_HOME"]) / "config.toml"
            if not absent:
                config.write_text('# disposable native config\n')
            host = native.NativeCanary(shutil.which("codex"), workspace, env,
                                      externally_isolated=True, approve_hooks=approve_hooks)
            with NativeClient(host.codex, environment=env, timeout=5) as client:
                host.rpc = client.call
                yield host, config

    def test_native_user_layer_cas_delete_and_owned_restore(self):
        with self.configuration() as (host, _config):
            original = host._read_config()
            host._prepare_config([])
            trusted = host._read_config()
            self.assertNotEqual(original["version"], trusted["version"])
            host._write_config(trusted, [{"keyPath": "check_for_update_on_startup", "value": False,
                                         "mergeStrategy": "replace"}])
            host._restore_config()
            restored = host._read_config()
            self.assertNotIn("projects", restored["config"])
            self.assertIs(restored["config"]["check_for_update_on_startup"], False)
            with self.assertRaises(ValueError):
                host._write_config(trusted, [{"keyPath": "model", "value": "must-not-write",
                                             "mergeStrategy": "replace"}])
            self.assertNotIn("model", host._read_config()["config"])
            print("NATIVE_CONFIG_EVIDENCE=" + json.dumps({"provider_responses": 0,
                "native_starts": 1, "cas_conflict_preserved": True, "owned_keys_removed": True,
                "unrelated_preserved": True, "version_example": restored["version"]}), flush=True)

    def test_native_dual_hash_and_disabled_approval_preserve_ownership(self):
        key = 'fixture-dual-hash'
        definition, content = 'sha256:' + 'a' * 64, 'sha256:' + 'b' * 64
        hook = {'key': key, 'currentHash': definition + '/' + content}
        for approve in (True, False):
            with self.subTest(approve_hooks=approve), self.configuration(approve_hooks=approve) as (host, _config):
                host._prepare_config([hook])
                written = host._read_config()['config']
                if approve:
                    self.assertEqual(written['hooks']['state'][key]['trusted_hash'], definition)
                    self.assertEqual(written['hooks']['state'][key]['trusted_content_hash'], content)
                else:
                    self.assertNotIn('hooks', written)
                host._restore_config()
                restored = host._read_config()['config']
                self.assertNotIn('hooks', restored)
                self.assertNotIn('projects', restored)
        print('NATIVE_DUAL_HASH_EVIDENCE=' + json.dumps({'native_starts': 2,
            'provider_responses': 0, 'dual_hash_roundtrip': True, 'disabled_approval_no_hook_write': True}), flush=True)

    def test_native_absent_user_file_is_observed_without_inventing_a_layer(self):
        with self.configuration(absent=True) as (host, config):
            self.assertFalse(config.exists())
            try:
                original = host._read_config()
            except native.NativeCanaryError as error:
                self.assertIn('exact native fixture user layer/version unavailable', str(error))
                with self.assertRaises(native.NativeCanaryError):
                    host._prepare_config([])
                self.assertFalse(config.exists())
                result = 'unavailable-before-write'
            else:
                self.assertEqual(original['config'], {})
                host._prepare_config([])
                self.assertTrue(config.exists())
                host._restore_config()
                self.assertFalse(config.exists())
                result = 'native-layer-restored-to-absent'
            print('NATIVE_ABSENT_FILE_EVIDENCE=' + json.dumps({'result': result,
                'native_starts': 1, 'provider_responses': 0}), flush=True)

