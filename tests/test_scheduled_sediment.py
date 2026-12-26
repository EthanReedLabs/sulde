"""Scheduled rollout config never implicitly enables a production publisher."""
import json
import os
from pathlib import Path
import plistlib
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests.test_knowledge_publish import load_auto

ROOT = Path(__file__).resolve().parents[1]


class ScheduledSedimentTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / 'data'
        self.auto = load_auto()
        environment = mock.patch.dict(os.environ, {
            'SULDE_KB_HOME': str(self.home), 'SULDE_STORAGE_CONFIG': '',
            'SULDE_STORAGE_EXPECTED': '', 'PYTHONDONTWRITEBYTECODE': '1'})
        environment.start()
        self.addCleanup(environment.stop)

    def policy(self, **changes):
        storage = runpy.run_path(str(ROOT / 'tools/kb-index/storage.py'))
        target = storage['resolve'](self.home)
        identity = target.describe()
        value = {'schema': 'sulde-scheduled-publication-v1', 'enabled': True,
                 **{key: identity[key] for key in ('backend', 'store_id', 'routing_epoch')},
                 'max_candidates': 3}
        value.update(changes)
        self.home.mkdir(exist_ok=True)
        (self.home / 'auto-sediment-policy.json').write_text(json.dumps(value))
        return target

    def cli(self, *arguments):
        return subprocess.run([sys.executable, '-B', str(ROOT / 'scripts/kb/auto-sediment.py'),
                               '--scheduled', *arguments], capture_output=True, text=True,
                              encoding='utf-8', errors='replace', env=os.environ.copy(), timeout=10)

    def test_installed_schedule_does_not_imply_publish(self):
        path = ROOT / 'templates/launchagents/com.sulde.auto-sediment.plist'
        with path.open('rb') as handle:
            arguments = plistlib.load(handle)['ProgramArguments']
        self.assertIn('--scheduled', arguments)
        self.assertNotIn('--publish', arguments)

    def test_actual_missing_policy_entry_is_disabled_without_creating_home(self):
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['status'], 'disabled')
        self.assertFalse(self.home.exists())

    def test_disabled_policy_never_reaches_provider_or_database(self):
        self.policy(enabled=False)
        before = {p.name: p.read_bytes() for p in self.home.iterdir()}
        result = self.cli('--llm-cmd', 'must-never-launch-provider {prompt}')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['status'], 'disabled')
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.home.iterdir()})

    def test_enabled_policy_binds_same_target_caps_batch_and_restores_environment(self):
        target = self.policy()
        def work(args, home):
            self.assertTrue(args.publish)
            self.assertEqual(args.max_candidates, 3)
            self.assertEqual(home, self.home)
            expected = json.loads(os.environ['SULDE_STORAGE_EXPECTED'])
            storage = runpy.run_path(str(ROOT / 'tools/kb-index/storage.py'))
            self.assertEqual(expected, storage['request_identity'](target))
            return 11
        with mock.patch.object(sys, 'argv', ['auto-sediment.py', '--scheduled']), \
             mock.patch.object(self.auto, 'run_work', side_effect=work) as runner:
            self.assertEqual(self.auto.main(), 11)
        runner.assert_called_once()
        self.assertEqual(os.environ['SULDE_STORAGE_EXPECTED'], '')

    def test_target_drift_and_malformed_policy_have_no_new_data_effect(self):
        for change in ({'store_id': 'different'}, {'routing_epoch': 1},
                       {'backend': 'postgres'}, {'enabled': 'true'},
                       {'max_candidates': True}, {'max_candidates': 0},
                       {'max_candidates': 6}, {'schema': 'unknown'},
                       {'extra': 'not a supported control'}):
            with self.subTest(change=change):
                self.policy(**change)
                before = {p.name: p.read_bytes() for p in self.home.iterdir()}
                result = self.cli()
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertEqual(before, {p.name: p.read_bytes() for p in self.home.iterdir()})

    def test_corrupt_and_oversized_policy_are_not_treated_as_enabled(self):
        self.policy()
        path = self.home / 'auto-sediment-policy.json'
        for value in ('not json', '[]', 'x' * 9000):
            with self.subTest(value=value[:15]):
                path.write_text(value)
                result = self.cli()
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertEqual([p.name for p in self.home.iterdir()], [path.name])

    def test_schedule_cannot_be_combined_with_explicit_write_or_other_modes(self):
        for arguments in (('--publish',), ('--decide-only',), ('--apply', 'old-run')):
            with self.subTest(arguments=arguments):
                result = self.cli(*arguments)
                self.assertEqual(result.returncode, 2)
                self.assertFalse(self.home.exists())

    def test_unexpected_downstream_failure_restores_request_binding(self):
        self.policy()
        with mock.patch.object(sys, 'argv', ['auto-sediment.py', '--scheduled']), \
             mock.patch.object(self.auto, 'run_work', side_effect=RuntimeError('injected')):
            with self.assertRaisesRegex(RuntimeError, 'injected'):
                self.auto.main()
        self.assertEqual(os.environ['SULDE_STORAGE_EXPECTED'], '')


if __name__ == '__main__':
    unittest.main()
