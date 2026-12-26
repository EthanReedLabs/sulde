"""Candidate query failures remain inspectable when global observation fails."""
from contextlib import ExitStack, redirect_stderr
import hashlib
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

from tests import test_candidate_codex_plugin as fixture


class CandidateQueryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture.CandidateDeploymentTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.module, self.installer = self.fixture.module, self.fixture.installer
        self.root = self.fixture.root.resolve()
        self.fixture.root = self.root
        self.calls = []
        self.fail_inventory = False
        self.fail_after = False
        self.inventory_calls = 0
        self.stderr = 'native initialize failed: SQLite unavailable; private-sentinel\n'

    def runner(self, command, **kwargs):
        self.calls.append(tuple(command))
        if command[-1] == '--version':
            output = self.installer.AUDITED_CODEX_VERSION + '\n'
        elif command[1:] == ['plugin', 'marketplace', 'list']:
            output = 'MARKETPLACE  ROOT\n'
        elif Path(command[-2]).name == 'codex_installed_inventory.py':
            self.inventory_calls += 1
            if self.fail_inventory or (self.fail_after and self.inventory_calls > 1):
                return self.installer.CommandResult(tuple(command), 1, '', self.stderr)
            output = '{"installed":[],"available":[]}'
        else:
            self.fail('unexpected subprocess: ' + repr(command))
        return self.installer.CommandResult(tuple(command), 0, output, '')

    def setup_boundary(self, stack):
        snapshot = self.installer.deployment_cas_snapshot
        # The production function captures its default runner at definition
        # time. Inject the subprocess boundary explicitly, keeping its body.
        stack.enter_context(mock.patch.object(self.installer, 'deployment_cas_snapshot',
            side_effect=lambda home, codex: snapshot(home, codex, runner=self.runner)))
        stack.enter_context(mock.patch.object(self.installer, 'run_command', self.runner))
        stack.enter_context(mock.patch.object(self.installer, 'default_kb_home', return_value=self.root/'kb'))
        stack.enter_context(mock.patch.object(self.installer, '_codex_command_identity', return_value={
            'codex_command': '/opt/codex', 'codex_command_sha256': 'c'*64}))
        # Make only the optional global diagnostic storage fail. The real
        # observer handles that failure; the real query/candidate code runs.
        stack.enter_context(mock.patch.object(self.installer.install_issue, 'query_failure',
                                             side_effect=OSError('global home unavailable')))

    def prepare(self, stack, name):
        identity = self.module._python_identity(Path(os.sys.executable))
        stack.enter_context(mock.patch.object(self.module, '_candidate_python', return_value=identity))
        stack.enter_context(mock.patch.object(self.module, '_source_identity', return_value={
            'commit': 'a'*40, 'tree': 'b'*40}))
        generation = {'runtime_tree_sha256':'e'*64, 'generation':'test:'+'e'*64,
                      'plugin_version':'test', 'platform':'posix'}
        artifact = SimpleNamespace(marketplace=self.root/'artifact', plugin_tree_sha256='d'*64,
                                   descriptor={'delivery_generation':generation})
        stack.enter_context(mock.patch.object(self.installer, '_stage_artifact', return_value=artifact))
        return self.module.prepare(candidate_home=self.root/'candidates', codex='/opt/codex',
                                   platform='posix', candidate_id=name)

    def saved(self, slot):
        files = list(slot.glob('query-failure-*.json'))
        self.assertEqual(len(files), 1)
        raw = files[0].read_bytes()
        document = json.loads(raw)
        self.assertEqual(document['query'], 'installed_inventory')
        self.assertEqual(document['reason'], 'query_exit')
        self.assertEqual(document['returncode'], 1)
        self.assertEqual(document['stderr'], self.stderr)
        if os.name != 'nt':
            self.assertEqual(files[0].stat().st_mode & 0o777, 0o600)
        return files[0], hashlib.sha256(raw).hexdigest()

    def test_normal_prepare_has_no_failure_record(self):
        with ExitStack() as stack:
            self.setup_boundary(stack)
            state = self.prepare(stack, 'normal')
        self.assertEqual(state['status'], 'prepared')
        self.assertEqual(self.inventory_calls, 1)
        self.assertEqual(list((self.root/'candidates/normal').glob('query-failure-*.json')), [])

    def test_prepare_failure_survives_unavailable_global_observer(self):
        self.fail_inventory = True
        output = io.StringIO()
        with ExitStack() as stack, redirect_stderr(output):
            self.setup_boundary(stack)
            with self.assertRaises(self.installer.InstallQueryError) as raised:
                self.prepare(stack, 'failed')
        slot = self.root/'candidates/failed'
        state = self.module.show(candidate_home=slot.parent, candidate_id=slot.name)
        self.assertEqual(state['status'], 'prepare_failed')
        self.assertFalse(state['promotion_consumed'])
        path, sha = self.saved(slot)
        self.assertEqual(state['query_diagnostic'], {'path': str(path), 'sha256': sha})
        self.assertEqual(self.inventory_calls, 1)
        self.assertNotIn('private-sentinel', output.getvalue()+str(raised.exception))
        self.assertEqual(raised.exception.query_diagnostic['stderr'], self.stderr)

    def test_local_diagnostic_failure_does_not_replace_query_error(self):
        self.fail_inventory = True
        atomic = self.module._atomic_json
        def unavailable(path, payload):
            if path.name.startswith('query-failure-'):
                raise OSError('local diagnostic unavailable')
            return atomic(path, payload)
        with ExitStack() as stack, redirect_stderr(io.StringIO()):
            self.setup_boundary(stack)
            stack.enter_context(mock.patch.object(self.module, '_atomic_json', side_effect=unavailable))
            with self.assertRaises(self.installer.InstallQueryError):
                self.prepare(stack, 'unavailable')
        state = self.module.show(candidate_home=self.root/'candidates', candidate_id='unavailable')
        self.assertEqual(state['status'], 'prepare_failed')
        self.assertEqual(state['query_diagnostic']['status'], 'unavailable')
        self.assertIn('query_exit', state['prepare_error'])

    def test_verify_preflight_keeps_state_and_private_query_fact(self):
        slot = self.root/'verify-preflight'; slot.mkdir()
        self.fixture.state(slot)
        before = (slot/'state.json').read_bytes()
        self.fail_inventory = True
        with ExitStack() as stack, redirect_stderr(io.StringIO()):
            self.setup_boundary(stack)
            stack.enter_context(mock.patch.object(self.module, '_candidate_environment'))
            with self.assertRaises(self.installer.InstallQueryError):
                self.module.verify(candidate_home=self.root, candidate_id=slot.name)
        self.assertEqual((slot/'state.json').read_bytes(), before)
        self.saved(slot)
        self.assertEqual(self.inventory_calls, 1)

    def test_failed_poststate_read_does_not_mask_original_artifact_failure(self):
        slot = self.root/'verify-poststate'; slot.mkdir()
        self.fixture.state(slot)
        artifact = slot/'artifact'
        with self.assertRaises(Exception) as expected:
            self.installer.validate_staged_marketplace(artifact, expected_version='0.2.5+candidate')
        self.fail_after = True
        with ExitStack() as stack, redirect_stderr(io.StringIO()):
            self.setup_boundary(stack)
            stack.enter_context(mock.patch.object(self.module, '_candidate_environment', return_value={}))
            with self.assertRaisesRegex(self.module.CandidateError, 'live state unconfirmed'):
                self.module.verify(candidate_home=self.root, candidate_id=slot.name)
        state = self.module.show(candidate_home=self.root, candidate_id=slot.name)
        self.assertEqual(state['status'], 'verification_failed')
        self.assertEqual(state['verification_error'], str(expected.exception))
        self.assertIsNone(state['live_preserved'])
        self.assertIsNone(state['live_poststate'])
        self.assertIn('query_exit', state['live_poststate_error'])
        self.saved(slot)
        self.assertEqual(self.inventory_calls, 2)

    def test_prepare_full_slot_failure_keeps_original_query_exception(self):
        self.fail_inventory = True
        atomic = self.module._atomic_json
        def full(path, payload):
            if path.name.startswith('query-failure-') or payload.get('status') == 'prepare_failed':
                raise OSError('slot unavailable after query')
            return atomic(path, payload)
        with ExitStack() as stack, redirect_stderr(io.StringIO()):
            self.setup_boundary(stack)
            stack.enter_context(mock.patch.object(self.module, '_atomic_json', side_effect=full))
            with self.assertRaises(self.installer.InstallQueryError) as raised:
                self.prepare(stack, 'full')
        self.assertEqual(raised.exception.candidate_state_failure['status'], 'unavailable')
        self.assertEqual(raised.exception.candidate_query_diagnostic['status'], 'unavailable')
        state = self.module.show(candidate_home=self.root/'candidates', candidate_id='full')
        self.assertEqual(state['status'], 'preparing')
        self.assertFalse(state['promotion_consumed'])

    def test_verify_full_slot_failure_keeps_artifact_and_readback_failures(self):
        slot = self.root/'verify-full'; slot.mkdir()
        self.fixture.state(slot)
        before = (slot/'state.json').read_bytes()
        self.fail_after = True
        atomic = self.module._atomic_json
        def full(path, payload):
            if path.name.startswith('query-failure-') or payload.get('status') == 'verification_failed':
                raise OSError('slot unavailable during failure recording')
            return atomic(path, payload)
        with ExitStack() as stack, redirect_stderr(io.StringIO()):
            self.setup_boundary(stack)
            stack.enter_context(mock.patch.object(self.module, '_candidate_environment', return_value={}))
            stack.enter_context(mock.patch.object(self.module, '_atomic_json', side_effect=full))
            with self.assertRaisesRegex(self.module.CandidateError, 'live state unconfirmed') as raised:
                self.module.verify(candidate_home=self.root, candidate_id=slot.name)
        original = raised.exception.__cause__
        self.assertIn('marketplace descriptor is missing', str(original))
        self.assertEqual(original.candidate_state_failure['status'], 'unavailable')
        self.assertIn('query_exit', original.candidate_state_failure['live_poststate_error'])
        self.assertEqual((slot/'state.json').read_bytes(), before)
