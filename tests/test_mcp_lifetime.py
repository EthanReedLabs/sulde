"""Actual staged MCP entry with cache/CWD loss at a live process boundary."""
import json
import importlib.util
import os
from pathlib import Path
import queue
import runpy
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

from tests.test_kb_mcp_entry import create_venv
from tests.synthetic_sedimentation import write_examples

ROOT = Path(os.environ.get('SULDE_MCP_LIFETIME_SOURCE', Path(__file__).resolve().parents[1]))


def load_contract():
    spec = importlib.util.spec_from_file_location('mcp_lifetime_contract', ROOT / 'scripts/kb/launcher_contract.py')
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class Client:
    def __init__(self, command, env, cwd):
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding='utf-8', errors='replace', env=env, cwd=cwd)
        self.rows = queue.Queue()
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()
        self.counter = 0

    def read(self):
        for line in self.process.stdout:
            self.rows.put(json.loads(line))

    def call(self, method, params=None):
        self.counter += 1
        request = dict(jsonrpc='2.0', id=self.counter, method=method)
        if params is not None:
            request['params'] = params
        self.process.stdin.write(json.dumps(request) + '\n')
        self.process.stdin.flush()
        result = self.rows.get(timeout=8)
        if result.get('id') != self.counter:
            raise AssertionError(result)
        return result

    def notify(self, method):
        self.process.stdin.write(json.dumps(dict(jsonrpc='2.0', method=method)) + '\n')
        self.process.stdin.flush()

    def close(self):
        self.process.stdin.close()
        try:
            self.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.process.kill()  # Only the isolated child owned by this test.
            self.process.wait(timeout=3)
        self.reader.join(timeout=1)
        self.process.stdout.close()
        stderr = self.process.stderr.read()
        self.process.stderr.close()
        return self.process.returncode, stderr


class LifetimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stage_dir = tempfile.TemporaryDirectory(prefix='mcp-lifetime-stage-')
        cls.stage = runpy.run_path(str(ROOT / 'scripts/release/stage_plugin.py'))
        cls.artifact = Path(cls.stage_dir.name).resolve() / 'codex'
        cls.stage['stage_codex'](ROOT, cls.artifact, 'posix')

    @classmethod
    def tearDownClass(cls):
        cls.stage_dir.cleanup()

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='mcp-lifetime-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.cache = self.root / 'host-cache'
        shutil.copytree(self.artifact / 'plugins/sulde', self.cache)
        self.runtime = self.cache / 'runtime'
        self.home = self.root / 'sulde'
        self.data = self.home / 'data/kb'
        self.data.mkdir(parents=True)
        create_venv(self.data)
        self.env = {**os.environ, 'SULDE_HOME': str(self.home), 'SULDE_KB_HOME': str(self.data),
            'SULDE_LAUNCHER_HOME': '', 'SULDE_MCP_OBSERVE_INITIALIZE': '0',
            'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONPATH': '', 'CODEX_HOME': str(self.root / 'codex'),
            'CLAUDE_CONFIG_DIR': str(self.root / 'claude')}
        self.contract = load_contract()
        with mock.patch.dict(os.environ, self.env):
            self.manifest = self.contract.install_launchers(self.home, self.runtime,
                data_home=self.data, interpreter_home=self.data, environment=self.env)
        snapshots = runpy.run_path(str(ROOT / 'scripts/kb/sulde_status_snapshot.py'))
        self.assertTrue(snapshots['write_snapshot'](self.data, line='sulde ready', healthy=True))
        self.snapshot = self.data / 'projections/sulde-statusline-v1.json'
        self.snapshot_bytes = self.snapshot.read_bytes()

    def start(self, cwd=None, plugin=False, command=None):
        command = command or ([str(self.cache / 'scripts/run-mcp.sh')] if plugin else
                             [sys.executable, '-B', str(self.home / 'bin/sulde-kb-mcp')])
        client = Client(command, self.env, cwd or self.cache)
        self.addCleanup(client.close)
        self.assertIn('result', client.call('initialize', dict(protocolVersion='2024-11-05',
            capabilities={}, clientInfo=dict(name='lifetime-test', version='1'))))
        client.notify('notifications/initialized')
        self.assertIn('result', client.call('tools/list'))
        return client

    def check_reads(self, client):
        row = client.call('tools/call', dict(name='kb_status', arguments={}))
        self.assertNotIn('error', row, row)
        result = row['result']
        self.assertFalse(result.get('isError'), result)
        status = json.loads(result['content'][0]['text'])
        self.assertEqual(status['snapshot_status'], 'fresh')
        row = client.call('tools/call', dict(name='engineering_query', arguments={'operation': 'describe'}))
        self.assertNotIn('error', row, row)
        self.assertFalse(row['result'].get('isError'), row)
        payload = json.loads(row['result']['content'][0]['text'])['payload']
        self.assertEqual(payload['operations']['query']['diagnosis'], 'available')
        self.assertEqual(self.snapshot.read_bytes(), self.snapshot_bytes)

    def test_normal_staged_entry(self):
        self.check_reads(self.start())

    def test_first_lazy_read_survives_cache_and_initial_cwd_removal(self):
        client = self.start()
        shutil.rmtree(self.cache)  # Isolated fixture only, after tools/list.
        self.check_reads(client)
        self.assertEqual(client.call('ping')['result'], {})

    def test_preloaded_then_new_lazy_reads_survive_cache_removal(self):
        client = self.start()
        self.check_reads(client)
        shutil.rmtree(self.cache)
        self.check_reads(client)
        self.assertIn('result', client.call('tools/list'))

    def test_original_working_directory_can_disappear_without_cache_loss(self):
        cwd = self.root / 'original-cwd'
        cwd.mkdir()
        client = self.start(cwd=cwd)
        shutil.rmtree(cwd)
        self.check_reads(client)

    @unittest.skipIf(os.name == 'nt', 'POSIX plugin route; native Windows entry not verified here')
    def test_plugin_script_uses_same_stable_mcp_payload(self):
        client = self.start(plugin=True)
        shutil.rmtree(self.cache)
        self.check_reads(client)

    def test_new_generation_and_rollback_keep_old_live_payload(self):
        original = self.manifest['launchers']['sulde-kb-mcp'].get('source_root')
        self.assertIsNotNone(original)
        client = self.start()
        changed = self.runtime / 'tools/kb-mcp/server.py'
        changed.write_bytes(changed.read_bytes() + b'\n# constructed next release\n')
        descriptor = self.cache / '.codex-plugin/plugin.json'
        content = json.loads(descriptor.read_text())
        content['version'] = '0.2.5+codex.20990101000000'
        descriptor.write_text(json.dumps(content), encoding='utf-8')
        self.stage['write_delivery_generation'](self.cache, 'posix')
        with mock.patch.dict(os.environ, self.env):
            second = self.contract.install_launchers(self.home, self.runtime,
                data_home=self.data, interpreter_home=self.data, environment=self.env)
        current = second['launchers']['sulde-kb-mcp']['source_root']
        self.assertNotEqual(original, current)
        fresh = self.start()
        self.check_reads(client)
        self.check_reads(fresh)
        shutil.rmtree(self.cache)
        with mock.patch.dict(os.environ, self.env):
            # Actual launcher publication from the previously retained payload.
            self.contract.install_launchers(self.home, Path(original), data_home=self.data,
                interpreter_home=self.data, environment=self.env)
        self.check_reads(client)
        self.check_reads(fresh)
        rolled_back = self.start(cwd=self.root)
        self.check_reads(rolled_back)
        self.assertTrue(Path(current).is_dir())

    def test_cachebuster_only_upgrade_keeps_identical_code_and_both_seals(self):
        original = Path(self.manifest['launchers']['sulde-kb-mcp']['source_root'])
        original_metadata = (original.parent / '.codex-plugin/generation.json').read_bytes()
        before_tree = self.contract.runtime_tree_digest(self.runtime)
        descriptor = self.cache / '.codex-plugin/plugin.json'
        content = json.loads(descriptor.read_text())
        content['version'] = '0.2.5+codex.20990101000000'
        descriptor.write_text(json.dumps(content), encoding='utf-8')
        self.stage['write_delivery_generation'](self.cache, 'posix')
        self.assertEqual(self.contract.runtime_tree_digest(self.runtime), before_tree)
        with mock.patch.dict(os.environ, self.env):
            second = self.contract.install_launchers(self.home, self.runtime,
                data_home=self.data, interpreter_home=self.data, environment=self.env)
        current = Path(second['launchers']['sulde-kb-mcp']['source_root'])
        self.assertNotEqual(original, current)
        self.assertEqual(self.contract.runtime_tree_digest(current), before_tree)
        self.assertEqual((original.parent / '.codex-plugin/generation.json').read_bytes(), original_metadata)
        self.check_reads(self.start())

    def test_corrupt_retained_payload_is_reported_and_not_overwritten(self):
        pinned = Path(self.manifest['launchers']['sulde-kb-mcp']['source_root'])
        server = pinned / 'tools/kb-mcp/server.py'
        server.write_bytes(server.read_bytes() + b'\n# isolated corruption\n')
        launch = subprocess.run([sys.executable, '-B', str(self.home / 'bin/sulde-kb-mcp')],
            input='', capture_output=True, text=True, encoding='utf-8', errors='replace',
            env=self.env, cwd=self.root, timeout=8)
        self.assertEqual(launch.returncode, 2, launch.stderr)
        self.assertEqual(launch.stdout, '')
        with mock.patch.dict(os.environ, self.env):
            result = self.contract.verify_installation(self.home, expected_source_root=self.runtime,
                data_home=self.data, environment=self.env)
            self.assertFalse(result['launchers']['sulde-kb-mcp']['healthy'])
            before = (self.home / 'bin/sulde-kb-mcp').read_bytes()
            with self.assertRaisesRegex(self.contract.LauncherContractError, 'retained MCP runtime digest'):
                self.contract.install_launchers(self.home, self.runtime, data_home=self.data,
                    interpreter_home=self.data, environment=self.env)
        self.assertEqual((self.home / 'bin/sulde-kb-mcp').read_bytes(), before)
        self.assertTrue(server.read_bytes().endswith(b'# isolated corruption\n'))

    def test_existing_generation_tamper_and_symlink_are_rejected(self):
        pinned = Path(self.manifest['launchers']['sulde-kb-mcp']['source_root'])
        metadata = pinned.parent / '.codex-plugin/generation.json'
        seal = json.loads(metadata.read_text())
        seal['generation'] = 'unknown'
        metadata.write_text(json.dumps(seal), encoding='utf-8')
        with mock.patch.dict(os.environ, self.env):
            with self.assertRaises(self.contract.LauncherContractError):
                self.contract.install_launchers(self.home, self.runtime, data_home=self.data,
                    interpreter_home=self.data, environment=self.env)
        slot = pinned.parent
        moved = slot.with_name('isolated-moved')
        slot.rename(moved)
        try:
            slot.symlink_to(moved, target_is_directory=True)
        except OSError:
            self.skipTest('host cannot create directory symlink')
        with mock.patch.dict(os.environ, self.env):
            with self.assertRaisesRegex(self.contract.LauncherContractError, 'symlink'):
                self.contract.install_launchers(self.home, self.runtime, data_home=self.data,
                    interpreter_home=self.data, environment=self.env)

    def test_publication_failure_preserves_current_launcher(self):
        before = (self.home / 'bin/sulde-kb-mcp').read_bytes()
        changed = self.runtime / 'scripts/kb/engineering_entry.py'
        changed.write_bytes(changed.read_bytes() + b'\n# constructed next release\n')
        self.stage['write_delivery_generation'](self.cache, 'posix')
        with mock.patch.dict(os.environ, self.env), mock.patch.object(
                self.contract.shutil, 'copytree', side_effect=OSError('injected disk error')):
            with self.assertRaisesRegex(OSError, 'injected disk error'):
                self.contract.install_launchers(self.home, self.runtime, data_home=self.data,
                    interpreter_home=self.data, environment=self.env)
        self.assertEqual((self.home / 'bin/sulde-kb-mcp').read_bytes(), before)
        self.check_reads(self.start())

    def test_relative_data_home_stays_bound_to_caller(self):
        self.env['SULDE_KB_HOME'] = os.path.relpath(self.data, self.cache)
        self.env['SULDE_HOME'] = os.path.relpath(self.home, self.cache)
        client = self.start()
        self.check_reads(client)
        self.database_read(remove_cache=True)
        self.check_reads(client)

    def test_misplaced_nonserver_flags_do_not_skip_stdio_integrity(self):
        pinned = Path(self.manifest['launchers']['sulde-kb-mcp']['source_root'])
        server = pinned / 'tools/kb-mcp/server.py'
        server.write_bytes(server.read_bytes() + b'\n# isolated corruption\n')
        for flag in ('--status', '--print-home', '--engineering-query'):
            with self.subTest(flag=flag):
                launch = subprocess.run([sys.executable, '-B', str(self.home / 'bin/sulde-kb-mcp'),
                    'unexpected', flag], input='', capture_output=True, text=True,
                    encoding='utf-8', errors='replace',
                    env=self.env, cwd=self.root, timeout=8)
                self.assertEqual(launch.returncode, 2, launch.stderr)
                self.assertEqual(launch.stdout, '')

    def test_claude_payload_normal_then_cache_removal(self):
        staged = self.root / 'claude-payload'
        self.stage['stage_claude'](ROOT, staged)
        self.cache = staged
        self.runtime = staged
        with mock.patch.dict(os.environ, self.env):
            self.manifest = self.contract.install_launchers(self.home, self.runtime,
                data_home=self.data, interpreter_home=self.data, environment=self.env)
        client = self.start()
        # Valid normal control before the same external filesystem fault.
        self.check_reads(client)
        shutil.rmtree(staged)
        self.check_reads(client)

    def test_claude_declared_manifest_entry_survives_cache_removal(self):
        staged = self.root / 'claude-declared'
        self.stage['stage_claude'](ROOT, staged)
        with mock.patch.dict(os.environ, self.env):
            self.contract.install_launchers(self.home, staged,
                data_home=self.data, interpreter_home=self.data, environment=self.env)
        route = json.loads((staged / '.claude-plugin/plugin.json').read_text())['mcpServers']['sulde_kb']
        command = [value.replace('${CLAUDE_PLUGIN_ROOT}', str(staged))
                   for value in [route['command'], *route.get('args', [])]]
        self.env.update(route.get('env', {}))
        project = self.root / 'unrelated-project'
        project.mkdir()
        client = self.start(cwd=project, command=command)
        self.check_reads(client)
        shutil.rmtree(staged)
        self.check_reads(client)

    def database_read(self, remove_cache=False):
        _, paths = write_examples(self.root / 'synthetic-documents')
        content = paths['work-model/synthetic-range-0'].read_text(encoding='utf-8')
        with mock.patch.object(sys, 'path', [str(self.runtime / 'tools/kb-index'), *sys.path]):
            store = runpy.run_path(str(self.runtime / 'tools/kb-index/document_store.py'))
        original = store['original']('knowledge/work-model/synthetic-range-0.md', content,
            'local', 'constructed lifetime fixture')
        database = self.data / 'kb.db'
        with sqlite3.connect(database) as connection:
            connection.execute('CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)')
            store['create_store'](connection)
            store['persist'](connection, 0, {original.document.doc_id: original})
        before = database.read_bytes()
        client = self.start()
        if remove_cache:
            shutil.rmtree(self.cache)
        row = client.call('tools/call', dict(name='kb_get', arguments={'doc_id': original.document.doc_id}))
        self.assertNotIn('error', row, row)
        self.assertFalse(row['result'].get('isError'), row)
        document = json.loads(row['result']['content'][0]['text'])
        self.assertEqual(document['content'], original.content)
        self.assertEqual(document['sha256'], original.document.sha256)
        self.assertEqual(document['authority'], 'knowledge_database')
        self.assertEqual(database.read_bytes(), before)

    def test_original_database_normal_control(self):
        self.database_read()

    def test_first_original_database_read_survives_cache_removal(self):
        self.database_read(remove_cache=True)

    def test_malformed_retained_root_is_diagnostic_not_a_verifier_crash(self):
        path = self.home / 'bin/.sulde-launchers.json'
        for value in (str(self.home / 'artifacts/mcp'), str(self.root / 'outside'), '', 7, {}):
            manifest = json.loads(json.dumps(self.manifest))
            manifest['launchers']['sulde-kb-mcp']['source_root'] = value
            path.write_text(json.dumps(manifest), encoding='utf-8')
            with self.subTest(value=value), mock.patch.dict(os.environ, self.env):
                observed = self.contract.verify_installation(self.home,
                    expected_source_root=self.runtime, data_home=self.data, environment=self.env)
                self.assertFalse(observed['launchers']['sulde-kb-mcp']['healthy'])

    def test_overlapping_output_or_data_is_rejected_before_copy_or_write(self):
        before = (self.home / 'bin/sulde-kb-mcp').read_bytes()
        nested = self.runtime / 'nested-output'
        seal = self.contract.delivery_generation(self.runtime)
        # Do not run the unsafe recursive-copy case on an old implementation.
        with mock.patch.object(self.contract.shutil, 'copytree', side_effect=AssertionError('unsafe copy')):
            with self.assertRaisesRegex(self.contract.LauncherContractError, 'overlaps'):
                self.contract.retain_mcp_runtime(nested, self.runtime, seal)
            with self.assertRaisesRegex(self.contract.LauncherContractError, 'overlaps'):
                self.contract.install_launchers(self.home, self.runtime,
                    data_home=nested, interpreter_home=self.data, environment=self.env)
        self.assertFalse(nested.exists())
        self.assertEqual((self.home / 'bin/sulde-kb-mcp').read_bytes(), before)
        self.check_reads(self.start())


if __name__ == '__main__':
    unittest.main()
