"""Native regressions found by the bounded Windows platform acceptance."""
from contextlib import closing
from contextlib import redirect_stderr
import argparse
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts/kb'))
import process_lifecycle as lifecycle


@unittest.skipUnless(os.name == 'nt', 'actual Windows handles and private storage')
class WindowsAcceptanceTests(unittest.TestCase):
    def test_owned_no_window_preserves_business_streams_and_exit(self):
        code = "import sys; print(sys.stdin.read(),end=''); print('error-marker',file=sys.stderr); raise SystemExit(7)"
        for flags in (0, subprocess.CREATE_NO_WINDOW):
            with self.subTest(creationflags=flags):
                process = lifecycle.spawn_owned(
                    [sys.executable, '-X', 'utf8', '-B', '-c', code],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    creationflags=flags)
                try:
                    output, error = process.communicate('中文 input'.encode('utf-8'), timeout=5)
                    self.assertEqual(process.returncode, 7, error)
                    self.assertEqual(output, '中文 input'.encode('utf-8'))
                    self.assertEqual(error.strip(), b'error-marker')
                finally:
                    lifecycle.dispose_owned(process)

    def test_private_publication_round_trip(self):
        import windows_secure_store as store
        with tempfile.TemporaryDirectory() as temporary:
            target = Path(temporary).resolve() / 'private'
            with closing(store.ensure_private_directory(target)) as directory:
                directory.publish('receipt.json', b'{"result":"ok"}\n')
                descriptor = directory.open('receipt.json', os.O_RDONLY)
                try:
                    self.assertEqual(os.read(descriptor, 1024), b'{"result":"ok"}\n')
                    directory.validate_leaf(descriptor, 'receipt.json')
                finally:
                    os.close(descriptor)

    def test_context_store_publication_reports_native_failure(self):
        from tests.test_platform_write_paths import WriteFixture, budget
        import task_context as context
        fixture = WriteFixture()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        params, root = fixture.params, fixture.root
        revision = context._revision(params)
        base, location = context.cache_location(root, params['binding'], revision)
        _, expected = context._cached(root, params['binding'], budget(), revision)
        result = context.query(root, params, budget())
        result = context._refresh_windows(root, params, budget(), result, revision, base, location, expected)
        self.assertEqual(result['cache_status'], 'published')
        self.assertIn('app.py', context.query(root, params, budget())['reused_paths'])

    def test_actual_target_is_a_member_of_the_owned_job(self):
        import ctypes as C
        from ctypes import wintypes as W
        from pipe_readiness import pipe_read_selector
        import selectors
        code = 'import os,sys; print(os.getpid(),flush=True); sys.stdin.buffer.read(1)'
        real_popen = subprocess.Popen
        def scheduled_return(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            time.sleep(.25)  # Let a native venv redirector run before assignment.
            return process
        with mock.patch.object(lifecycle.subprocess, 'Popen', side_effect=scheduled_return):
            process = lifecycle.spawn_owned([sys.executable, '-B', '-c', code],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        handle = None
        kernel = C.WinDLL('kernel32', use_last_error=True)
        kernel.OpenProcess.argtypes, kernel.OpenProcess.restype = [W.DWORD, W.BOOL, W.DWORD], W.HANDLE
        kernel.IsProcessInJob.argtypes, kernel.IsProcessInJob.restype = [W.HANDLE, W.HANDLE, C.POINTER(W.BOOL)], W.BOOL
        kernel.CloseHandle.argtypes, kernel.CloseHandle.restype = [W.HANDLE], W.BOOL
        selector = pipe_read_selector()
        try:
            selector.register(process.stdout, selectors.EVENT_READ)
            self.assertTrue(selector.select(5), 'target must publish its actual PID')
            pid = int(process.stdout.readline())
            handle = kernel.OpenProcess(0x1000, False, pid)
            if not handle:
                raise C.WinError(C.get_last_error())
            membership = W.BOOL()
            if not kernel.IsProcessInJob(handle, process._sulde_windows_job, C.byref(membership)):
                raise C.WinError(C.get_last_error())
            self.assertTrue(membership.value, 'the actual interpreter, not only its redirector, must be in the owned job')
        finally:
            selector.close()
            if handle:
                kernel.CloseHandle(handle)
            try:
                process.communicate(b'x', timeout=5)
            finally:
                lifecycle.dispose_owned(process)

    def test_capacity_rejects_actual_hard_link(self):
        import windows_secure_store as store
        from task_context import _windows_store_size
        from tests.test_platform_write_paths import budget
        from tests.windows_fixtures import hardlinked_pair
        with hardlinked_pair() as (root, original, alias):
            self.assertEqual((root / original).stat().st_nlink, 2)
            self.assertTrue(os.path.samefile(root / original, root / alias))
            with closing(store.Directory(root)) as directory:
                with self.assertRaisesRegex(PermissionError, 'exactly one hard link'):
                    _windows_store_size(directory, budget())


class CaseArchiveTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.source = self.root / 'collector' / 'cases.json'
        self.target = self.root / 'archive' / 'cases.json'
        self.source.parent.mkdir(mode=0o700)
        self.target.parent.mkdir(mode=0o700)
        spec = importlib.util.spec_from_file_location('native_acceptance_runner', ROOT / 'scripts/kb/run-isolated-tests.py')
        self.runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.runner)

    def collection(self, path=None):
        from verification_plan import publish_cases
        assertion = {'method': 'assertTrue', 'actual_sha256': 'a' * 64,
                     'expected_sha256': 'a' * 64, 'passed': True}
        cases = [{'id': 'archive_fixture.test_' + str(index),
                  'outcome': 'failed' if index == 0 else 'passed',
                  'assertions': [assertion] * 8} for index in range(70)]
        return publish_cases(path or self.source, cases, {'status': 'fixture'}, complete=True, tests_run=70)

    def owner_recovery(self, *, hold_directory):
        import windows_secure_store as store
        self.target.write_bytes(b'existing-result-must-not-change')
        args = argparse.Namespace(tests=['fixture'], start='tests', pattern='test_*.py',
            case_results=self.target, sealed_plan=None, no_reuse=False, production_diagnostics=False)
        observed = {'result': None, 'error': None}
        def cleanup():
            lease = observed.get('lease')
            if lease is not None:
                lease.close()
            roots = [observed.get('owner')]
            if observed.get('retained') is not None:
                roots.append(observed['retained'].parent)
            for root in roots:
                if root is not None and root.exists():
                    if (root.parent != Path(tempfile.gettempdir()).resolve()
                            or not root.name.startswith(('sulde-tests-', 'sulde-case-recovery-'))):
                        raise ValueError('refuse unrelated fixture cleanup')
                    shutil.rmtree(root)
        self.addCleanup(cleanup)
        def collect(command, **kwargs):
            path = Path(command[command.index('--collect-unittest') + 1])
            observed['owner'], observed['case_root'] = path.parent.parent, path.parent
            self.collection(path)
            observed['before'] = {p.relative_to(path.parent).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                                  for p in path.parent.rglob('*.json')}
            if hold_directory:
                observed['lease'] = store.Directory(path.parent)
            return subprocess.CompletedProcess(command, 1)
        real_retain = self.runner.retain_case_results
        def retain(source, owner):
            try:
                result = real_retain(source, owner)
            except OSError as error:
                observed['retention_winerror'] = error.winerror
                raise
            observed['retained'] = result
            return result
        diagnostic = io.StringIO()
        with mock.patch.object(self.runner, 'parse_args', return_value=args), \
                mock.patch.object(self.runner, 'preflight_os_test_isolation'), \
                mock.patch.object(self.runner.subprocess, 'run', side_effect=collect), \
                mock.patch.object(self.runner, 'retain_case_results', side_effect=retain), \
                mock.patch.dict(os.environ, {'SULDE_AUDIT_CURSOR_HOME': str(self.root / 'cursors')}), \
                redirect_stderr(diagnostic):
            try:
                observed['result'] = self.runner.main()
            except OSError as error:
                observed['error'] = error
        observed['diagnostic'] = diagnostic.getvalue()
        self.assertEqual(self.target.read_bytes(), b'existing-result-must-not-change')
        return observed

    @unittest.skipUnless(os.name == 'nt', 'actual native directory move/cleanup')
    def test_main_archive_failure_moves_observations_before_normal_owner_cleanup(self):
        observed = self.owner_recovery(hold_directory=False)
        self.assertIsNone(observed['error'])
        self.assertEqual(observed['result'], 1)
        self.assertFalse(observed['owner'].exists())
        after = {p.relative_to(observed['retained']).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in observed['retained'].rglob('*.json')}
        self.assertEqual(after, observed['before'])

    @unittest.skipUnless(os.name == 'nt', 'actual no-delete directory lease')
    def test_main_double_failure_retains_original_owner_and_every_case_page(self):
        observed = self.owner_recovery(hold_directory=True)
        self.assertEqual(observed.get('retention_winerror'), 32, observed['diagnostic'])
        after = {p.relative_to(observed['case_root']).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in observed['case_root'].rglob('*.json')}
        self.assertEqual(after, observed['before'], 'archive and move failure must not delete original observations')
        self.assertIsNone(observed['error'])
        self.assertEqual(observed['result'], 1)
        self.assertIn(str(observed['case_root']), observed['diagnostic'])

    def test_paged_archive_keeps_exact_failed_observations_and_consumer_readback(self):
        from verification_plan import observed_case
        collection = self.collection()
        self.assertTrue(collection['case_pages']['pages'])
        self.runner.archive_case_results(self.source, self.target)
        self.assertEqual(self.source.read_bytes(), self.target.read_bytes())
        for page in collection['case_pages']['pages']:
            self.assertEqual((self.source.parent / page['path']).read_bytes(),
                             (self.target.parent / page['path']).read_bytes())
        row = {**collection, 'cases_ref': {'path': 'cases.json',
            'sha256': hashlib.sha256(self.target.read_bytes()).hexdigest()}}
        def read(root, path, *, max_bytes):
            raw = (root / path).read_bytes()
            self.assertLessEqual(len(raw), max_bytes)
            return raw
        result = observed_case(row, 'archive_fixture.test_0', self.target.parent, read)
        self.assertEqual(result['outcome'], 'failed')
        with self.assertRaisesRegex(ValueError, 'unused output name'):
            self.runner.archive_case_results(self.source, self.target)

    def test_corrupt_page_is_rejected_before_archive_publication(self):
        from engineering_contract import canonical_bytes
        collection = self.collection()
        path = self.source.parent / collection['case_pages']['pages'][0]['path']
        page = json.loads(path.read_bytes())
        page['cases'][0]['outcome'] = 'error'
        path.write_bytes(canonical_bytes(page) + b'\n')
        with self.assertRaisesRegex(ValueError, 'page digest'):
            self.runner.archive_case_results(self.source, self.target)
        self.assertFalse(self.target.exists())
        self.assertFalse(self.target.with_name('cases.json.pages').exists())

    def test_failed_archive_keeps_exact_observations_outside_disposable_owner(self):
        self.collection()
        source = self.source.parent.with_name('case-results')
        self.source.parent.rename(source)
        original = (source / 'cases.json').read_bytes()
        retained = self.runner.retain_case_results(source / 'cases.json', self.root)
        self.assertEqual(retained.parent.parent, self.root.parent)
        self.assertTrue(retained.parent.name.startswith('sulde-case-recovery-'))
        self.addCleanup(shutil.rmtree, retained.parent)
        self.assertFalse(source.exists())
        self.assertEqual((retained / 'cases.json').read_bytes(), original)
        with self.assertRaisesRegex(ValueError, 'exact disposable owner'):
            self.runner.retain_case_results(retained / 'cases.json', self.root)

    def test_release_selector_compatibility_entry_reuses_the_same_runtime(self):
        import runpy
        from pipe_readiness import pipe_read_selector
        entry = runpy.run_path(str(ROOT / 'scripts/release/pipe_read_selector.py'))
        self.assertIs(entry['pipe_read_selector'], pipe_read_selector)
