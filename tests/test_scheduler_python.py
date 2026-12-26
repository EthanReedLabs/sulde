from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import plistlib
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests.test_codex_plugin_install import load_installer

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipIf(os.name == 'nt', 'macOS scheduler uses POSIX executable fixtures')
class SchedulerPythonTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='scheduler python ')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.runtime = self.root / 'plugin/runtime'
        self.scripts = self.runtime / 'scripts/kb'
        self.scripts.mkdir(parents=True)
        shutil.copytree(ROOT / 'sulde', self.runtime / 'sulde', ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        for name in ('install-agents.sh', 'platform_runtime.py', 'observer_runner.py',
                     'experience_maintenance.py', 'file_lock.py', 'pipe_readiness.py',
                     'process_lifecycle.py', 'sulde_paths.py'):
            shutil.copy2(ROOT / 'scripts/kb' / name, self.scripts / name)
        (self.scripts / 'life-health.py').write_text(
            'import json,sys\nprint(json.dumps({"version":list(sys.version_info[:2])}))\n', encoding='utf-8')
        templates = self.runtime / 'templates/launchagents'
        templates.mkdir(parents=True)
        self.label = 'com.sulde.hook-observer'
        shutil.copy2(ROOT / 'templates/launchagents' / (self.label + '.plist'), templates)
        descriptor = self.runtime.parent / '.codex-plugin/plugin.json'
        descriptor.parent.mkdir()
        descriptor.write_text('{"name":"sulde","version":"1.2.3+fixture"}', encoding='utf-8')
        self.kb = self.root / 'kb'
        self.kb.mkdir()
        self.launchagents = self.root / 'LaunchAgents'
        self.launchagents.mkdir()
        digest = hashlib.sha256()
        for path in sorted(self.runtime.rglob('*')):
            if path.is_file():
                relative = path.relative_to(self.runtime).as_posix().encode()
                digest.update(len(relative).to_bytes(8, 'big'))
                digest.update(relative)
                digest.update(path.read_bytes())
        binding = {'source_root': str(self.runtime), 'runtime_root': str(self.runtime),
                   'runtime_tree_sha256': digest.hexdigest(), 'generation': '1.2.3+fixture:' + digest.hexdigest()}
        self.deployment = self.kb / 'deployment-generation.json'
        self.deployment.write_text(json.dumps({**binding, 'provider': 'codex',
            'schema': 'sulde-installed-deployment-generation-v1', 'schema_version': 1,
            'plugin_version': '1.2.3+fixture',
            'status': 'installed_degraded', 'operational_ready': False, 'managed_labels': [self.label]}), encoding='utf-8')
        (self.kb / 'bin').mkdir()
        (self.kb / 'bin/.sulde-launchers.json').write_text(json.dumps(binding), encoding='utf-8')
        self.provider = self.executable('provider', '#!/bin/sh\nexit 0\n')
        self.launchctl = self.executable('launchctl', f'''#!{sys.executable}
import json,sys,plistlib
from pathlib import Path
root=Path({str(self.root)!r})
path=root/'loaded.json'
labels=json.loads(path.read_text()) if path.exists() else []
args=sys.argv[1:]
if args==['list']:
    for label in labels: print('-\\t0\\t'+label)
else:
    with (root/'launchctl-calls').open('a') as out: out.write(' '.join(args)+'\\n')
    label=plistlib.loads(Path(args[1]).read_bytes())['Label'] if args[0] in ('load','unload') else args[1]
    labels=[v for v in labels if v!=label]
    if args[0]=='load': labels.append(label)
    path.write_text(json.dumps(labels))
''')
        self.env = {**os.environ, 'HOME': str(self.root), 'TMPDIR': str(self.root),
            'SULDE_PLATFORM_NAME': 'Darwin', 'SULDE_KB_HOME': str(self.kb),
            'SULDE_LAUNCHAGENTS_DIR': str(self.launchagents), 'SULDE_LAUNCHCTL': str(self.launchctl),
            'SULDE_CODEX_EXE': str(self.provider), 'PYTHONDONTWRITEBYTECODE': '1'}
        for name in ('SULDE_HOME', 'SULDE_SCHEDULER_PYTHON', 'SULDE_DEPLOYMENT_LOCK_DIR', 'SULDE_LAUNCHER_HOME'):
            self.env.pop(name, None)

    def executable(self, relative, text):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')
        path.chmod(0o755)
        return path

    def python(self, relative):
        return self.executable(relative, '#!/bin/sh\nexec ' + shlex.quote(sys.executable) + ' "$@"\n')

    def install(self):
        return subprocess.run([str(self.scripts / 'install-agents.sh'), '--provider', 'codex',
            '--runtime-root', str(self.runtime), '--accept-llm-data-egress'], env=self.env,
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=30)

    def assert_observer(self, expected):
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        declaration = plistlib.loads((self.launchagents / (self.label + '.plist')).read_bytes())
        argv = declaration['ProgramArguments']
        self.assertEqual(argv[0], str(expected))
        self.assertEqual(argv[argv.index('--python') + 1], str(expected))
        self.assertEqual(argv[argv.index('--result-file') + 3], str(expected))
        old_log = self.kb / 'hook-observer.log'
        old_log.write_bytes(b'keep prior evidence\n')
        execution = subprocess.run(argv, env={**self.env, **declaration['EnvironmentVariables']},
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=15)
        self.assertEqual(execution.returncode, 0, execution.stderr)
        snapshot = json.loads((self.kb / 'logs/hook-observer-last.json').read_text(encoding='utf-8'))
        self.assertEqual(snapshot['child_returncode'], 0)
        self.assertEqual(snapshot['status'], 'ready')
        self.assertFalse(snapshot['business_replayed'])
        self.assertEqual(old_log.read_bytes(), b'keep prior evidence\n')
        self.assertIn('"version": [3,', (self.kb / 'logs/hook-observer-active.log').read_text(encoding='utf-8'))
        self.assertFalse(list(self.runtime.rglob('*.pyc')))
        self.assertFalse(list(self.runtime.rglob('__pycache__')))

    def test_explicit_python_normal_control(self):
        self.env['SULDE_SCHEDULER_PYTHON'] = sys.executable
        self.assert_observer(Path(sys.executable))

    def test_default_uses_kb_python_instead_of_path_python(self):
        dedicated = self.python('kb/venv/bin/python')
        self.executable('path/python3', '#!/bin/sh\nexit 19\n')
        self.env['PATH'] = str(self.root / 'path') + ':/usr/bin:/bin'
        self.assert_observer(dedicated)

    def test_explicit_python_wins_over_kb_default(self):
        self.executable('kb/venv/bin/python', '#!/bin/sh\nexit 19\n')
        selected = self.python('selected/python')
        self.env['SULDE_SCHEDULER_PYTHON'] = str(selected)
        self.assert_observer(selected)

    def test_without_kb_python_uses_path_python(self):
        selected = self.python('path/python3')
        self.env['PATH'] = str(selected.parent) + ':/usr/bin:/bin'
        self.assert_observer(selected)

    def test_missing_or_nonexecutable_override_preserves_state(self):
        self.python('kb/venv/bin/python')
        bad = self.root / 'bad-python'
        for present in (False, True):
            with self.subTest(present=present):
                if present:
                    bad.write_text('not executable', encoding='utf-8')
                    bad.chmod(0o600)
                self.env['SULDE_SCHEDULER_PYTHON'] = str(bad)
                before = self.deployment.read_bytes()
                result = self.install()
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn('not executable', result.stderr)
                self.assertEqual(self.deployment.read_bytes(), before)
                self.assertFalse((self.root / 'launchctl-calls').exists())
                self.assertFalse((self.kb / 'runtime-owner.json').exists())

    def test_nonexecutable_kb_python_does_not_silently_fallback(self):
        selected = self.python('kb/venv/bin/python')
        selected.chmod(0o600)
        before = self.deployment.read_bytes()
        result = self.install()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('not executable', result.stderr)
        self.assertEqual(self.deployment.read_bytes(), before)
        self.assertFalse((self.root / 'launchctl-calls').exists())

    @unittest.skipUnless(sys.platform == 'darwin', 'uses the actual macOS system Python')
    def test_unsupported_system_python_rejected_before_mutation(self):
        old = Path('/usr/bin/python3')
        version = subprocess.check_output([str(old), '-c', 'import sys;print(sys.version_info.minor)'],
            text=True, encoding='utf-8', errors='replace').strip()
        if int(version) >= 10:
            self.skipTest('system Python no longer reproduces the 3.9 boundary')
        self.env['SULDE_SCHEDULER_PYTHON'] = str(old)
        before = self.deployment.read_bytes()
        result = self.install()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('supported Python', result.stderr)
        self.assertEqual(self.deployment.read_bytes(), before)
        self.assertFalse((self.root / 'launchctl-calls').exists())

    def test_unverified_target_cannot_supply_preflight_code(self):
        marker = self.root / 'unverified-code-executed'
        (self.scripts / 'platform_runtime.py').write_text(
            'from pathlib import Path\nPath(' + repr(str(marker)) + ').write_text("executed")\n'
            'PYTHON_RANGE=((3,10),(3,14))\n', encoding='utf-8')
        self.env['SULDE_SCHEDULER_PYTHON'] = sys.executable
        result = subprocess.run([str(ROOT / 'scripts/kb/install-agents.sh'), '--provider', 'codex',
            '--runtime-root', str(self.runtime), '--accept-llm-data-egress'], env=self.env,
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=15)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('deployment generation mismatch', result.stderr)
        self.assertFalse(marker.exists(), 'unverified target code executed before its identity check')

    def test_parent_installer_passes_runtime_python_and_preserves_override(self):
        installer = load_installer()
        selected = self.python('kb/venv/bin/python')
        script = self.runtime / 'scripts/kb/install-agents.sh'
        for override in (None, str(self.root / 'explicit-python')):
            captured = []
            class Captured(RuntimeError):
                pass
            def runner(argv, **kwargs):
                captured.append((argv, kwargs['environment']))
                raise Captured()
            with mock.patch.dict(os.environ, self.env, clear=True):
                if override is not None:
                    os.environ['SULDE_SCHEDULER_PYTHON'] = override
                with self.assertRaises(Captured):
                    installer._scheduler_reconcile_installed_generation(installed_path=self.runtime.parent,
                        kb_home=self.kb, codex=str(self.provider), deployment_lock_token='fixture', runner=runner)
            argv, env = captured[0]
            self.assertEqual(argv[0], str(script))
            self.assertEqual(env.get('SULDE_SCHEDULER_PYTHON'), override or str(selected))


if __name__ == '__main__':
    unittest.main()
