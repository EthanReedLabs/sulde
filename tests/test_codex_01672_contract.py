"""The new installation target must not rewrite historical execution facts."""
import hashlib
from pathlib import Path
import tempfile
import unittest

from tests import test_codex_plugin_install as install_fixture
from tests import test_codex_tool_results as result_fixture
from codex_cli_contract import (AUDITED_CODEX_VERSION, AUDITED_ROLLOUT_VERSIONS,
                                CodexCliContractError, bound_codex_executable)
from codex_tool_results import decode


class Codex01672ContractTests(unittest.TestCase):
    def test_new_target_preserves_historical_rollout_versions(self):
        self.assertEqual(AUDITED_CODEX_VERSION, 'codex-cli 0.177.4')
        self.assertEqual(AUDITED_ROLLOUT_VERSIONS, frozenset({'0.166.0','0.167.1','0.167.2','0.168.0','0.172.0','0.177.4'}))
        self.assertNotIn('0.167.3', AUDITED_ROLLOUT_VERSIONS)

    def test_historical_and_new_results_use_the_real_consumer(self):
        fixture = result_fixture.CodexToolResultTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        for version in ('0.166.0','0.167.1','0.167.2','0.168.0','0.172.0','0.177.4'):
            with self.subTest(version=version):
                fixture.write((0,7), cli_version=version)
                raw = fixture.path.read_bytes()
                header = raw.splitlines()[0].decode('utf-8')
                result = decode(header, raw, fixture.payload, limit=10)
                self.assertEqual([r['exit_code'] for r in result['failures']], [7])
                self.assertNotEqual(result['coverage'], 'unconfirmed')

    def test_existing_executable_binding_does_not_follow_the_new_default(self):
        with tempfile.TemporaryDirectory(prefix='codex-old-binding-') as temporary:
            binary = Path(temporary).resolve()/'codex'
            binary.write_bytes(b'old installation-bound executable')
            authority = {'production_codex_executable':str(binary),
                         'production_codex_resolved_executable':str(binary),
                         'codex_executable_sha256':hashlib.sha256(binary.read_bytes()).hexdigest(),
                         'codex_version':'codex-cli 0.167.1'}
            self.assertEqual(bound_codex_executable(authority), binary)
            binary.write_bytes(b'changed executable at same path')
            with self.assertRaisesRegex(CodexCliContractError, 'bytes drifted'):
                bound_codex_executable(authority)

    def test_exact_installation_target_and_rejected_versions(self):
        installer = install_fixture.load_installer()
        calls = []
        for version in ('0.177.4','0.172.0','0.178.0'):
            def runner(command, **kwargs):
                calls.append(tuple(command))
                return installer.CommandResult(tuple(command),0,'codex-cli '+version+'\n','')
            if version=='0.177.4':
                self.assertEqual(installer._codex_version_preflight(Path('codex'), runner), 'codex-cli 0.177.4')
            else:
                with self.assertRaisesRegex(installer.InstallError, 'exactly codex-cli 0.177.4'):
                    installer._codex_version_preflight(Path('codex'), runner)
        self.assertEqual(calls, [('codex','--version')]*3)
