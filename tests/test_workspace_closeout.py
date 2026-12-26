"""Real Git/CLI resource observations; no production state or Git writes by Sulde."""
from __future__ import annotations

import json
import hashlib
import io
import os
from pathlib import Path
import subprocess
import shutil
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(os.environ.get('SULDE_WORKSPACE_TEST_ROOT', Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(ROOT / 'scripts/kb'))


class WorkspaceCloseoutTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='sulde-workspace-closeout-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo, self.source = self.root / 'repo', self.root / 'task space'
        self.home = self.root / 'home'
        self.repo.mkdir()
        self.git(self.repo, 'init', '-b', 'dev')
        self.git(self.repo, 'config', 'user.name', 'Fixture')
        self.git(self.repo, 'config', 'user.email', 'fixture@example.com')
        (self.repo / '.gitignore').write_text('ignored/\n')
        (self.repo / 'base.txt').write_text('base\n')
        self.git(self.repo, 'add', '.')
        self.git(self.repo, 'commit', '-m', 'base')
        self.git(self.repo, 'worktree', 'add', '-b', 'task/probe', str(self.source))
        (self.source / 'code.txt').write_text('actual change\n')
        self.git(self.source, 'add', 'code.txt')
        self.git(self.source, 'commit', '-m', 'task')
        self.git(self.repo, 'merge', '--ff-only', 'task/probe')
        self.contract = self.root / 'contract.json'
        self.contract.write_text(
            json.dumps({
                'intent_id': 'closeout',
                'objective': 'finish exact local task',
                'acceptance_criteria': ['actual resource readback'],
                'workspace_root': str(self.source),
                'mode': 'enforce',
            }, indent=2) + '\n',
            encoding='utf-8',
        )
        self.contract_bytes = self.contract.read_bytes()

    @staticmethod
    def git(path, *args):
        result = subprocess.run(['git', '-C', str(path), *args], capture_output=True,
            timeout=15)
        if result.returncode:
            raise AssertionError(result.stderr.decode('utf-8', 'surrogateescape'))
        return result.stdout.decode('utf-8', 'surrogateescape').strip()

    def cli(self, *args, cwd=None, entry=None):
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', SULDE_KB_HOME=str(self.home),
                   SULDE_HOME=str(self.root / 'sulde'))
        return subprocess.run([sys.executable, '-B', str(entry or ROOT / 'scripts/kb/intent-guardian.py'),
            *map(str, args), '--home', str(self.home)], cwd=cwd or self.source,
            capture_output=True, text=True, encoding='utf-8', errors='replace',
            timeout=15, env=env)

    def release(self):
        result = self.cli('release-completed-workspace', self.repo,
            '--contract', self.contract, '--provider', 'codex', '--session-id', 'unmapped')
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def finalize(self, record):
        result = self.cli('finalize-workspace-cleanup', '--record', record, cwd=self.repo)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def remove_resources(self):
        self.git(self.repo, 'worktree', 'remove', str(self.source))
        self.git(self.repo, 'branch', '-d', 'task/probe')

    def test_real_git_normal_control(self):
        self.assertEqual(self.git(self.source, 'status', '--porcelain=v1'), '')
        self.assertEqual(self.git(self.source, 'rev-parse', 'HEAD'),
                         self.git(self.repo, 'rev-parse', 'HEAD'))
        self.git(self.repo, 'merge-base', '--is-ancestor', 'task/probe', 'dev')
        self.assertTrue((self.source / 'code.txt').is_file())

    def test_legacy_spelling_without_mapping_is_non_authorizing_observation(self):
        result = self.release()
        self.assertEqual(result['status'], 'ready', result)
        self.assertFalse(result['authorizing'])
        self.assertFalse(result['git_mutation_performed'])
        self.assertTrue(self.source.is_dir())
        self.assertEqual(self.contract.read_bytes(), self.contract_bytes)
        self.assertTrue(Path(result['record_path']).is_file())
        self.assertFalse((self.home / 'intent').exists())

    def test_actual_agent_sequence_preserves_late_files_and_resumes_partial_removal(self):
        initial = self.release()
        record = Path(initial['record_path'])
        late = self.source / 'late report.json'
        late.write_text('{"actual":"evidence"}\n')
        digest = hashlib.sha256(late.read_bytes()).hexdigest()
        pending = self.finalize(record)
        self.assertEqual(pending['status'], 'pending')
        self.assertIn('classify_commit_or_preserve_files', pending['remaining'])
        self.assertIn('late report.json', [p['path'] for p in pending['files']['paths']])
        denied = subprocess.run(['git', '-C', str(self.repo), 'worktree', 'remove', str(self.source)],
                                capture_output=True, text=True, encoding="utf-8", errors="replace")
        self.assertNotEqual(denied.returncode, 0)
        self.assertTrue(late.exists())
        archive = self.root / 'preserved-report.json'
        late.rename(archive)  # Agent file disposition, not a Sulde action.
        self.assertEqual(hashlib.sha256(archive.read_bytes()).hexdigest(), digest)
        self.assertEqual(self.finalize(record)['status'], 'ready')
        self.git(self.repo, 'worktree', 'remove', str(self.source))
        half = self.finalize(record)
        self.assertEqual(half['status'], 'pending')
        self.assertEqual(half['remaining'], ['remove_branch'])
        self.assertIsNotNone(half['observed']['branch_head'])
        self.git(self.repo, 'branch', '-d', 'task/probe')
        for _ in range(2):
            final = self.finalize(record)
            self.assertEqual(final['status'], 'complete')
            self.assertEqual(final['remaining'], [])
            self.assertIsNone(final['observed']['branch_head'])
            self.assertFalse(final['observed']['source_exists'])
            self.assertFalse(final['observed']['worktree_registered'])
        self.assertFalse(self.source.exists())
        self.assertTrue(record.is_file())
        self.assertEqual(self.contract.read_bytes(), self.contract_bytes)

    def test_ignored_evidence_is_reported_and_not_deleted(self):
        folder = self.source / 'ignored'
        folder.mkdir()
        original = folder / 'probe.log'
        original.write_text('unique evidence')
        result = self.release()
        self.assertEqual(result['status'], 'pending')
        self.assertTrue(any(p['status'] == '!!' for p in result['files']['paths']))
        self.assertEqual(original.read_text(), 'unique evidence')

    def test_removing_resources_cannot_discharge_known_unhandled_files(self):
        folder = self.source / 'ignored'
        folder.mkdir()
        (folder / 'unique.log').write_text('must have an Agent disposition')
        record = self.release()['record_path']
        self.remove_resources()  # Git can discard ignored files without --force.
        for _ in range(2):
            value = self.finalize(record)
            self.assertEqual(value['status'], 'pending', value)
            self.assertIn('verify_file_disposition_from_task_evidence', value['remaining'])
            self.assertIsNone(value['files']['count'])
            self.assertGreater(value['files']['last_observed_count'], 0)
            self.assertFalse(value['observed']['source_exists'])
            self.assertIsNone(value['observed']['branch_head'])
        self.assertFalse(self.source.exists())

    def test_unmerged_new_commit_is_not_ready(self):
        (self.source / 'code.txt').write_text('new unmerged result')
        self.git(self.source, 'commit', '-am', 'new result')
        result = self.release()
        self.assertIn('integrate_original_task_head', result['remaining'])
        self.assertFalse(result['observed']['original_head_integrated'])
        self.assertEqual(result['status'], 'pending')

    def test_source_head_change_invalidates_old_observation(self):
        record = self.release()['record_path']
        (self.source / 'code.txt').write_text('new commit')
        self.git(self.source, 'commit', '-am', 'later')
        result = self.finalize(record)
        self.assertIn('source_identity_changed', result['remaining'])
        self.assertIn('source_branch_changed', result['remaining'])
        self.assertEqual(result['status'], 'pending')

    def test_branch_rename_is_reported_while_source_is_observable(self):
        record = self.release()['record_path']
        self.git(self.source, 'branch', '-m', 'task/renamed')
        result = self.finalize(record)
        self.assertIn('source_identity_changed', result['remaining'])
        self.assertEqual(self.git(self.source, 'branch', '--show-current'), 'task/renamed')

    def test_recreated_branch_is_not_hidden_by_saved_completion(self):
        record = self.release()['record_path']
        self.remove_resources()
        self.assertEqual(self.finalize(record)['status'], 'complete')
        (self.repo / 'base.txt').write_text('later integration')
        self.git(self.repo, 'commit', '-am', 'advance')
        self.git(self.repo, 'branch', 'task/probe')
        result = self.finalize(record)
        self.assertEqual(result['status'], 'pending')
        self.assertIn('source_branch_changed', result['remaining'])
        self.assertTrue(self.git(self.repo, 'show-ref', '--verify', 'refs/heads/task/probe'))

    def test_another_worktree_holding_branch_is_retained(self):
        record = self.release()['record_path']
        self.git(self.repo, 'worktree', 'remove', str(self.source))
        other = self.root / 'other worker'
        self.git(self.repo, 'worktree', 'add', str(other), 'task/probe')
        result = self.finalize(record)
        self.assertIn('source_branch_registered_elsewhere', result['remaining'])
        self.assertEqual(result['observed']['branch_registered_elsewhere'], [str(other)])
        self.assertTrue((other / 'code.txt').is_file())

    def test_integration_head_advance_is_allowed_but_branch_switch_is_not_hidden(self):
        record = self.release()['record_path']
        (self.repo / 'base.txt').write_text('integration advance')
        self.git(self.repo, 'commit', '-am', 'integration advance')
        self.assertEqual(self.finalize(record)['status'], 'ready')
        self.git(self.repo, 'switch', '-c', 'unrelated')
        result = self.finalize(record)
        self.assertEqual(result['status'], 'unavailable')
        self.assertIn('identity changed', result['diagnostic'])
        self.assertTrue(self.source.exists())

    def test_primary_and_long_lived_workspaces_are_not_disposable(self):
        self.git(self.repo, 'branch', '-m', 'task/primary')
        result = self.cli('release-completed-workspace', self.source, '--workspace', self.repo)
        value = json.loads(result.stdout)
        self.assertIn('not_a_disposable_task_workspace', value['remaining'])
        self.git(self.repo, 'branch', '-m', 'dev')
        value = json.loads(self.cli('release-completed-workspace', self.source,
                                   '--workspace', self.repo).stdout)
        self.assertIn('not_a_disposable_task_workspace', value['remaining'])
        self.assertTrue((self.repo / 'base.txt').exists())

    def test_explicit_source_ignores_corrupt_legacy_contract(self):
        self.contract.write_text('{broken ledger')
        result = self.cli('release-completed-workspace', self.repo, '--workspace', self.source,
                          '--contract', self.contract)
        value = json.loads(result.stdout)
        self.assertEqual(value['status'], 'ready')
        self.assertEqual(self.contract.read_text(), '{broken ledger')

    def test_checkpoint_inside_disposable_source_is_unavailable(self):
        self.home = self.source / 'ignored' / 'kb'
        result = self.release()
        self.assertEqual(result['status'], 'unavailable', result)
        self.assertTrue(result['task_continues'])
        self.assertFalse(self.home.exists())

    def test_relative_home_returns_absolute_record_that_survives_cwd_change(self):
        self.home = Path('../shared-state')
        value = self.release()
        self.assertEqual(value['status'], 'ready')
        record = Path(value['record_path'])
        self.remove_resources()
        different_cwd = self.repo / 'integration-cwd'
        different_cwd.mkdir()
        final = self.cli('finalize-workspace-cleanup', '--record', record, cwd=different_cwd)
        self.assertEqual(json.loads(final.stdout)['status'], 'complete', final.stdout)
        self.assertTrue(record.is_absolute(), value)

    def test_finalize_rejects_a_record_copied_inside_source_without_rewriting_it(self):
        original = Path(self.release()['record_path'])
        inside = self.source / 'ignored' / 'record.json'
        inside.parent.mkdir()
        inside.write_bytes(original.read_bytes())
        before = inside.read_bytes()
        value = self.finalize(inside)
        self.assertEqual(value['status'], 'unavailable')
        self.assertTrue(value['task_continues'])
        self.assertEqual(inside.read_bytes(), before)

    def test_home_symlink_into_source_does_not_create_a_record(self):
        alias = self.root / 'data-alias'
        ignored = self.source / 'ignored'
        ignored.mkdir()
        alias.symlink_to(ignored, target_is_directory=True)
        self.home = alias / 'kb'
        value = self.release()
        self.assertEqual(value['status'], 'unavailable')
        self.assertFalse((ignored / 'kb').exists())

    def test_atomic_write_failure_keeps_old_record_and_does_not_lock_git(self):
        import workspace_closeout as closeout
        record = Path(self.release()['record_path'])
        before = record.read_bytes()
        with mock.patch.object(closeout.os, 'replace', side_effect=OSError('injected replace failure')):
            with self.assertRaisesRegex(OSError, 'replace failure'):
                closeout.finalize(record)
        self.assertEqual(record.read_bytes(), before)
        self.assertEqual(list(record.parent.glob('.observe-*')), [])
        self.git(self.repo, 'branch', 'task/still-works')
        self.assertEqual(self.finalize(record)['status'], 'ready')

    def test_git_timeout_is_unavailable_not_saved_green(self):
        import workspace_closeout as closeout
        record = Path(self.release()['record_path'])
        before = record.read_bytes()
        output = io.StringIO()
        args = SimpleNamespace(action='finalize-workspace-cleanup', record=record, contract=None)
        with mock.patch.object(closeout.subprocess, 'run', side_effect=subprocess.TimeoutExpired('git', 5)):
            with mock.patch('sys.stdout', output):
                self.assertEqual(closeout.cli(args, self.home), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result['status'], 'unavailable')
        self.assertTrue(result['task_continues'])
        self.assertEqual(record.read_bytes(), before)
        self.assertEqual(self.finalize(record)['status'], 'ready')

    def test_corrupt_record_is_retained_without_false_completion(self):
        record = Path(self.release()['record_path'])
        record.write_text('{interrupted or corrupt')
        value = self.finalize(record)
        self.assertEqual(value['status'], 'unavailable')
        self.assertTrue(value['task_continues'])
        self.assertEqual(record.read_text(), '{interrupted or corrupt')
        self.assertTrue(self.source.exists())

    def test_record_symlink_never_overwrites_its_target(self):
        record = Path(self.release()['record_path'])
        original = self.root / 'private-original.json'
        original.write_text('keep me')
        record.unlink()
        record.symlink_to(original)
        self.assertEqual(self.finalize(record)['status'], 'unavailable')
        self.assertEqual(original.read_text(), 'keep me')

    def test_file_lock_contention_is_nonblocking_and_git_still_works(self):
        from file_lock import lock_exclusive_nonblocking, unlock
        record = Path(self.release()['record_path'])
        before = record.read_bytes()
        with record.with_suffix('.lock').open('r+') as lock:
            lock_exclusive_nonblocking(lock)
            try:
                result = self.finalize(record)
                self.assertEqual(result['status'], 'unavailable')
                self.assertTrue(result['task_continues'])
            finally:
                unlock(lock)
        self.assertEqual(record.read_bytes(), before)
        self.git(self.repo, 'branch', 'task/no-guardian-gate')
        self.assertEqual(self.finalize(record)['status'], 'ready')

    def test_missing_directory_does_not_hide_stale_git_registration(self):
        record = self.release()['record_path']
        shutil.rmtree(self.source)  # External filesystem loss in the isolated fixture.
        value = self.finalize(record)
        self.assertEqual(value['status'], 'pending')
        self.assertFalse(value['observed']['source_exists'])
        self.assertTrue(value['observed']['worktree_registered'])
        self.assertIn('remove_worktree', value['remaining'])

    def test_foreign_repository_is_unavailable_without_a_record(self):
        foreign = self.root / 'foreign'
        foreign.mkdir()
        self.git(foreign, 'init', '-b', 'dev')
        self.git(foreign, 'config', 'user.name', 'Fixture')
        self.git(foreign, 'config', 'user.email', 'fixture@example.com')
        (foreign / 'base').write_text('foreign')
        self.git(foreign, 'add', '.')
        self.git(foreign, 'commit', '-m', 'foreign')
        value = json.loads(self.cli('release-completed-workspace', foreign,
                                    '--workspace', self.source).stdout)
        self.assertEqual(value['status'], 'unavailable')
        self.assertIn('different repositories', value['diagnostic'])
        self.assertFalse(self.home.exists())
        self.assertEqual((foreign / 'base').read_text(), 'foreign')

    def test_both_cli_actions_work_with_all_legacy_imports_unavailable(self):
        from tests import test_advisory_cli_isolation as isolation
        fault = self.root / 'fault-log'
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', SULDE_KB_HOME=str(self.home))
        base = [sys.executable, '-B', '-c', isolation.DRIVER,
                str(ROOT / 'scripts/kb/intent-guardian.py'), str(fault),
                json.dumps(sorted(isolation.LEGACY)), '-']
        release = subprocess.run([*base, 'release-completed-workspace', str(self.repo),
            '--workspace', str(self.source), '--home', str(self.home)], cwd=self.source,
            env=env, capture_output=True, text=True, timeout=15, encoding="utf-8", errors="replace")
        self.assertEqual(release.returncode, 0, release.stderr)
        value = json.loads(release.stdout)
        self.assertEqual(value['status'], 'ready')
        result = subprocess.run([*base, 'finalize-workspace-cleanup', '--record', value['record_path'],
            '--home', str(self.home)], cwd=self.repo, env=env,
            capture_output=True, text=True, timeout=15, encoding="utf-8", errors="replace")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['status'], 'ready')
        self.assertFalse(fault.exists(), fault.read_text() if fault.exists() else '')

    def test_same_repository_pending_hint_has_no_git_or_file_write(self):
        import workspace_closeout as closeout
        record = Path(self.release()['record_path'])
        before = record.read_bytes()
        with mock.patch.object(closeout, '_git', side_effect=AssertionError('must not scan Git')):
            self.assertIn('资源收尾提示', closeout.pending_hint({'cwd': str(self.repo)}, self.home))
            self.assertEqual(closeout.pending_hint({'cwd': str(self.root / 'unrelated')}, self.home), '')
        self.assertEqual(record.read_bytes(), before)
        self.remove_resources()
        self.finalize(record)
        self.assertEqual(closeout.pending_hint({'cwd': str(self.repo)}, self.home), '')

    def test_pending_hint_does_not_route_to_another_nested_worktree(self):
        import workspace_closeout as closeout
        self.release()
        second = self.repo / '.worktrees' / 'other-task'
        self.git(self.repo, 'worktree', 'add', '-b', 'task/other', str(second), 'dev')
        self.assertEqual(closeout.pending_hint({'cwd': str(second)}, self.home), '')
        self.assertIn('资源收尾提示', closeout.pending_hint({'cwd': str(self.repo)}, self.home))

    def test_actual_prompt_hook_delivers_advice_without_permission_fields(self):
        self.release()
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', SULDE_KB_HOME=str(self.home),
                   SULDE_HOME=str(self.root / 'sulde'))
        payload = {'hook_event_name': 'UserPromptSubmit', 'client': 'codex',
                   'cwd': str(self.repo), 'session_id': 'unmapped', 'prompt': 'continue existing task'}
        result = subprocess.run([sys.executable, '-B', str(ROOT / 'hooks/run_hook.py'), 'user_prompt_submit.py'],
            input=json.dumps(payload), cwd=self.repo, env=env, capture_output=True, text=True, timeout=15, encoding="utf-8", errors="replace")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('资源收尾提示', result.stdout)
        self.assertNotIn('permissionDecision', result.stdout)
        self.assertTrue(self.source.exists())

    def test_ordinary_task_without_records_creates_nothing(self):
        import workspace_closeout as closeout
        self.assertFalse(self.home.exists())
        self.assertEqual(closeout.pending_hint({'cwd': str(self.repo)}, self.home), '')
        self.assertFalse(self.home.exists())

    def test_packaged_cli_and_prompt_hook_match_source_for_both_hosts(self):
        for host in ('claude', 'codex'):
            with self.subTest(host=host):
                artifact = self.root / ('artifact-' + host)
                staged = subprocess.run([sys.executable, '-B', str(ROOT / 'scripts/release/stage_plugin.py'),
                    '--target', host, '--output', str(artifact)], cwd=ROOT,
                    capture_output=True, text=True, timeout=60, encoding="utf-8", errors="replace")
                self.assertEqual(staged.returncode, 0, staged.stderr)
                runtime = artifact if host == 'claude' else artifact / 'plugins/sulde/runtime'
                for relative in ('scripts/kb/workspace_closeout.py', 'scripts/kb/intent-guardian.py'):
                    self.assertEqual((runtime / relative).read_bytes(), (ROOT / relative).read_bytes())
                entry = runtime / 'scripts/kb/intent-guardian.py'
                result = self.cli('release-completed-workspace', self.repo,
                                  '--workspace', self.source, entry=entry)
                self.assertEqual(result.returncode, 0, result.stderr)
                value = json.loads(result.stdout)
                self.assertEqual(value['status'], 'ready')
                result = self.cli('finalize-workspace-cleanup', '--record', value['record_path'],
                                  cwd=self.repo, entry=entry)
                self.assertEqual(json.loads(result.stdout)['status'], 'ready')
                env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', PYTHONPATH='',
                    SULDE_KB_HOME=str(self.home), SULDE_HOME=str(self.root / 'sulde'))
                payload = {'hook_event_name': 'UserPromptSubmit', 'client': host,
                           'cwd': str(self.repo), 'session_id': 'no-mapping', 'prompt': 'continue'}
                command = ([sys.executable, '-B', str(runtime / 'hooks/run_hook.py'), 'user_prompt_submit.py']
                           if host == 'claude' else [sys.executable, '-B',
                               str(artifact / 'plugins/sulde/scripts/user-prompt-submit.py')])
                hook = subprocess.run(command,
                    input=json.dumps(payload), cwd=self.repo, env=env,
                    capture_output=True, text=True, timeout=15, encoding="utf-8", errors="replace")
                self.assertEqual(hook.returncode, 0, hook.stderr)
                if host == 'codex':
                    output = json.loads(hook.stdout)
                    self.assertEqual(set(output), {'hookSpecificOutput'})
                    self.assertEqual(set(output['hookSpecificOutput']), {'hookEventName', 'additionalContext'})
                    self.assertIn('资源收尾提示', output['hookSpecificOutput']['additionalContext'])
                else:
                    self.assertIn('资源收尾提示', hook.stdout)
                self.assertNotIn('permissionDecision', hook.stdout)
                self.assertEqual(list(artifact.rglob('*.pyc')), [])


if __name__ == '__main__':
    unittest.main()
