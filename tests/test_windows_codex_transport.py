"""Native pipe regressions, runnable on Windows without a model or installation."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import shutil
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/release"))
from tests.test_codex_plugin_install import load_installer
import codex_hook_trust as trust


HANDSHAKE = '''import json, sys
request = json.loads(sys.stdin.readline())
assert request['method'] == 'initialize'
print(json.dumps({'id': request['id'], 'result': {'userAgent': 'fixture'}}), flush=True)
notification = json.loads(sys.stdin.readline())
assert notification['method'] == 'initialized'
sys.stdin.read()
'''

RPC = '''import json, sys
for line in sys.stdin:
    request = json.loads(line)
    if 'id' not in request:
        continue
    result = {'userAgent': 'fixture'} if request['method'] == 'initialize' else {'data': []}
    print(json.dumps({'id': request['id'], 'result': result}), flush=True)
'''


class NativePipeTransportTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows audited CLI contract")
    def test_windows_version_matches_current_audit(self):
        installer = load_installer()
        self.assertEqual(installer.AUDITED_CODEX_VERSION, "codex-cli 0.177.4")
        def runner(command, **kwargs):
            return installer.CommandResult(tuple(command), 0, "codex-cli 0.177.4\n", "")
        self.assertEqual(
            installer._codex_version_preflight(Path("fixture-codex"), runner),
            "codex-cli 0.177.4",
        )

    @unittest.skipUnless(os.name == "nt", "Windows audited CLI contract")
    def test_windows_rejects_old_future_and_decorated_versions(self):
        installer = load_installer()
        for code, stdout in (
            (0, "codex-cli 0.163.0\n"), (0, "codex-cli 0.167.0\n"), (0, "codex-cli 0.172.0\n"),
            (0, "wrapper codex-cli 0.177.4\n"), (1, "codex-cli 0.177.4\n"),
        ):
            def runner(command, **kwargs):
                return installer.CommandResult(tuple(command), code, stdout, "")
            with self.subTest(stdout=stdout), self.assertRaises(installer.InstallError):
                installer._codex_version_preflight(Path("fixture-codex"), runner)

    def test_installer_handshake_uses_real_anonymous_pipes(self):
        installer = load_installer()
        result = installer._app_server_initialize_handshake(
            [sys.executable, "-u", "-c", HANDSHAKE],
            environment=dict(os.environ), timeout=3,
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout)["result"]["userAgent"], "fixture")

    def test_initialize_without_response_or_complete_line_is_rejected(self):
        installer = load_installer()
        for code in ("pass", "import sys; sys.stdout.write('{\"id\":0}'); sys.stdout.flush()"):
            with self.subTest(code=code), self.assertRaises(installer.InstallError):
                installer._app_server_initialize_handshake(
                    [sys.executable, "-u", "-c", code],
                    environment=dict(os.environ), timeout=.5,
                )

    def test_configuration_client_reads_rpc_over_real_anonymous_pipes(self):
        original_popen = subprocess.Popen

        def spawn_fixture(command, **kwargs):
            self.assertEqual(command, ["fixture-codex", "app-server", "--listen", "stdio://"])
            return original_popen([sys.executable, "-u", "-c", RPC], **kwargs)

        with mock.patch.object(trust.subprocess, "Popen", side_effect=spawn_fixture):
            with trust.NativeClient("fixture-codex", timeout=3) as client:
                process = client.process
                self.assertEqual(client.call("hooks/list", {"cwds": [str(ROOT)]}), {"data": []})
            self.assertEqual(process.returncode, 0)

    def test_pipe_reader_handles_stderr_and_large_response(self):
        installer = load_installer()
        code = HANDSHAKE.replace(
            "request = json.loads(sys.stdin.readline())",
            "request = json.loads(sys.stdin.readline())\n"
            "sys.stderr.write('x' * 131072); sys.stderr.flush()",
        ).replace("'fixture'", "'x' * 131072")
        result = installer._app_server_initialize_handshake(
            [sys.executable, "-u", "-c", code],
            environment=dict(os.environ), timeout=5,
        )
        self.assertEqual(len(json.loads(result.stdout)["result"]["userAgent"]), 131072)
        self.assertEqual(len(result.stderr), 131072)


@unittest.skipUnless(
    os.name == "nt" and os.environ.get("CODEX_CONTRACT_AUDIT_LIVE") == "1",
    "explicit native Windows CLI audit required",
)
class WindowsNativeCliAuditTests(unittest.TestCase):
    def test_real_help_strict_config_handshake_and_readonly_inventory(self):
        installer = load_installer()
        executable = (os.environ.get("SULDE_TEST_CODEX_EXECUTABLE")
                      or shutil.which("codex.exe") or shutil.which("codex"))
        self.assertIsNotNone(executable)
        result = installer._codex_cli_installed_smoke(Path(executable), installer.run_command)
        self.assertEqual(result["version"], "codex-cli 0.177.4")
        with tempfile.TemporaryDirectory(prefix="sulde-native-pipe-audit-") as home:
            environment = dict(os.environ, CODEX_HOME=home)
            with trust.NativeClient(executable, environment=environment, timeout=10) as client:
                inventory = client.call("hooks/list", {"cwds": [str(ROOT)]})
                self.assertEqual(inventory["data"][0]["errors"], [])


if __name__ == "__main__":
    unittest.main()
