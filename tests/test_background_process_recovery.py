"""A01.3: real process loss at persistent boundaries, using active cursor/experience stores.

Fault wrappers stop only after/before the real writer. They do not manufacture
consumer results. All input, canonical facts, cursors and signals are temporary.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import selectors
import signal
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(os.environ.get('SULDE_TEST_SOURCE_ROOT', Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(ROOT / 'scripts/kb'))


def load_kb(name: str):
    spec = importlib.util.spec_from_file_location('bg_recovery_' + name.replace('-', '_'), ROOT / 'scripts/kb' / f'{name}.py')
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                     allow_nan=False).encode()).hexdigest()


def audit_event(identity: str) -> dict:
    return {
        'schema': 'sulde-advisory-audit-v1',
        'event_id': identity,
        'at': '2026-11-11T00:00:00+00:00',
        'provider': 'codex',
        'outcome': 'observed',
    }


def _record_event_fact(home: Path, exp, event: dict):
    ev_digest = digest(event)
    record = exp.build_record(
        task_id=f'audit:{event["event_id"]}',
        run_id=f'run:{ev_digest[:16]}',
        project_id='background-recovery-fixture',
        session_id='background-session',
        task_instance_id=ev_digest[:16],
        problem_type='advisory_audit_observation',
        symptom='Background audit observation requires review',
        handling='Retain observation in canonical experience store',
        outcome='inconclusive',
        result='observed',
        evidence=[exp.evidence_item('audit_event', 'Original audit event digest', event)],
        source_summary='Audit observation only; no execution authority',
        occurred_at=event['at'],
        affected_components=['background-consumer'],
    )
    return exp.record(home, record)


def worker(home: Path, mode: str) -> None:
    cursors = load_kb('audit_cursor')
    exp = load_kb('agent-experience')
    locks = load_kb('file_lock')
    source = home / 'audit/events.jsonl'
    checkpoint = home / 'governance/audit-cursors' / (digest('audit/events.jsonl') + '.json')
    if mode == 'advance_cursor':
        old = cursors.load_cursor(checkpoint)
        scanned = cursors.scan_increment(
            source,
            runtime_generation='background-audit-consumer-v1',
            cursor=old,
            enforce_event_generation=False,
            chunked=True,
            max_rows=1,
        )
        cursors.save_cursor(checkpoint, scanned.cursor, expected_digest=cursors.cursor_digest(old))
        print(json.dumps({'pid': os.getpid(), 'offset': scanned.cursor.offset}), flush=True)
        return

    def stop_at(boundary: str) -> None:
        if mode == boundary:
            os._exit(73)
        if mode == 'pause_' + boundary:
            print(json.dumps({'pid': os.getpid(), 'boundary': boundary}), flush=True)
            if sys.stdin.buffer.read(1) != b'x':
                os._exit(74)

    def record_fact(event: dict):
        stop_at('before_record')
        result = _record_event_fact(home, exp, event)
        stop_at('after_record')
        return result

    def save_checkpoint(*args, **kwargs):
        stop_at('before_cursor')
        result = cursors.save_cursor(*args, **kwargs)
        stop_at('after_cursor')
        return result

    lock_dir = home / 'governance'
    lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = lock_dir / '.audit-consumer.lock'
    with lock_path.open('a+', encoding='utf-8') as lock_handle:
        try:
            locks.lock_exclusive_nonblocking(lock_handle)
        except BlockingIOError:
            print(json.dumps({'pid': os.getpid(), 'result': {'status': 'degraded', 'reason': 'lock_busy'}}), flush=True)
            return
        try:
            old = cursors.load_cursor(checkpoint) if checkpoint.exists() else None
            expected_digest = cursors.cursor_digest(old) if old is not None else None
            scanned = cursors.scan_increment(
                source,
                runtime_generation='background-audit-consumer-v1',
                cursor=old,
                enforce_event_generation=False,
                chunked=True,
            )
            recorded = 0
            for row in scanned.rows:
                record_fact(row)
                recorded += 1
            if scanned.rows or old is None:
                save_checkpoint(checkpoint, scanned.cursor, expected_digest=expected_digest)
            status = 'degraded' if scanned.incomplete_tail or scanned.remaining_bytes > 0 else 'ready'
            result = {
                'status': status,
                'rows_checked': len(scanned.rows),
                'recorded': recorded,
                'remaining_bytes': scanned.remaining_bytes,
                'incomplete_tail': scanned.incomplete_tail,
            }
        except cursors.AuditCursorError as error:
            result = {'status': 'degraded', 'reason': type(error).__name__}
        finally:
            locks.unlock(lock_handle)
    print(json.dumps({'pid': os.getpid(), 'result': result}), flush=True)


@unittest.skipUnless(os.name == 'posix', 'native POSIX process and pipe proof; Windows acceptance is separate')
class ProcessRecoveryTests(unittest.TestCase):
    def setUp(self):
        owner = tempfile.TemporaryDirectory(prefix='sulde-a013-')
        self.addCleanup(owner.cleanup)
        self.home = Path(owner.name).resolve()
        self.source = self.home / 'audit/events.jsonl'
        self.source.parent.mkdir(parents=True)
        self.checkpoint = self.home / 'governance/audit-cursors' / (digest('audit/events.jsonl') + '.json')
        self.store = self.home / 'experience/agent.jsonl'
        self.events = []
        self.trace = []

    def append(self, name):
        event = audit_event(name)
        with self.source.open('a', encoding='utf-8') as output:
            output.write(json.dumps(event) + '\n')
            output.flush()
            os.fsync(output.fileno())
        self.source.chmod(0o600)
        self.events.append(event)

    def command(self, mode):
        return [sys.executable, '-B', str(Path(__file__).resolve()), '--worker', str(self.home), mode]

    def run_worker(self, mode='normal', expected=0):
        result = subprocess.run(self.command(mode), capture_output=True, text=True,
            encoding='utf-8', errors='replace', timeout=15,
            env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'})
        self.assertEqual(result.returncode, expected, result.stderr)
        output = json.loads(result.stdout) if result.stdout else None
        self.trace.append({'mode': mode, 'exit_code': result.returncode, 'output': output})
        return output

    def pause(self):
        process = subprocess.Popen(self.command('pause_before_cursor'), stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8', errors='replace',
            env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'})
        def close():
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=5)
        self.addCleanup(close)
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            self.assertTrue(selector.select(10), 'worker never reached persistent boundary')
        message = json.loads(process.stdout.readline())
        self.assertEqual(message['boundary'], 'before_cursor')
        self.assertEqual(message['pid'], process.pid)
        self.trace.append({'mode': 'paused_before_cursor', 'pid': process.pid})
        return process

    def capture(self, label):
        destination = os.environ.get('SULDE_A013_CAPTURE_ROOT')
        if not destination:
            return
        target = Path(destination) / self._testMethodName / label
        target.mkdir(parents=True, exist_ok=False)
        manifest = {}
        for name, path in [('source.jsonl', self.source), ('canonical.jsonl', self.store), ('cursor.json', self.checkpoint)]:
            if path.exists():
                raw = path.read_bytes()
                with (target / name).open('xb') as out:
                    out.write(raw)
                manifest[name] = {'sha256': hashlib.sha256(raw).hexdigest(), 'bytes': len(raw)}
        metadata = {
            'expected_event_digests': [digest(event) for event in self.events],
            'facts': len(self.rows()),
            'trace': self.trace,
            'files': manifest,
            'source_sha256': {
                name: hashlib.sha256((ROOT / 'scripts/kb' / name).read_bytes()).hexdigest()
                for name in ('agent-experience.py', 'audit_cursor.py', 'experience_maintenance.py')
            },
        }
        (target / 'CASE.json').write_text(json.dumps(metadata, indent=2) + '\n')

    def rows(self):
        return [json.loads(line) for line in self.store.read_text().splitlines()] if self.store.exists() else []

    def assert_facts(self, expected):
        rows = self.rows()
        self.assertEqual(len(rows), len(expected))
        self.assertEqual(len({row['experience_id'] for row in rows}), len(expected))
        self.assertEqual(
            {row['evidence'][0]['sha256'] for row in rows},
            {digest(event) for event in expected},
        )

    def seed(self):
        self.append('seed')
        result = self.run_worker()
        self.assertEqual(result['result']['status'], 'ready')
        self.assert_facts(self.events)
        return self.checkpoint.read_bytes()

    def assert_caught_up(self):
        self.assert_facts(self.events)
        self.assertEqual(json.loads(self.checkpoint.read_bytes())['offset'], self.source.stat().st_size)
        before = self.store.read_bytes(), self.checkpoint.read_bytes()
        result = self.run_worker()
        self.assertEqual(result['result']['status'], 'ready')
        self.assertEqual((self.store.read_bytes(), self.checkpoint.read_bytes()), before)
        return result

    def test_normal_control_uses_distinct_processes_and_keeps_durable_bytes(self):
        self.append('one')
        first = self.run_worker()
        second = self.assert_caught_up()
        self.assertNotEqual(first['pid'], second['pid'])
        self.assertNotIn(os.getpid(), (first['pid'], second['pid']))
        self.capture('caught-up')

    def test_exit_before_after_fact_and_cursor_recovers_without_duplicates(self):
        for boundary, facts, advanced in [('before_record', 0, False), ('after_record', 1, False),
                                           ('before_cursor', 3, False), ('after_cursor', 3, True)]:
            with self.subTest(boundary=boundary), tempfile.TemporaryDirectory(prefix='boundary-', dir=self.home) as directory:
                previous = self.home, self.source, self.store, self.checkpoint, self.events
                self.home = Path(directory)
                self.source = self.home / 'audit/events.jsonl'
                self.source.parent.mkdir(parents=True)
                self.store = self.home / 'experience/agent.jsonl'
                self.checkpoint = self.home / 'governance/audit-cursors' / (digest('audit/events.jsonl') + '.json')
                self.events = []
                try:
                    before = self.seed()
                    for index in range(3):
                        self.append('new-' + str(index))
                    self.run_worker(boundary, expected=73)
                    self.assert_facts(self.events[:1 + facts])
                    if advanced:
                        self.assertEqual(json.loads(self.checkpoint.read_bytes())['offset'], self.source.stat().st_size)
                    else:
                        self.assertEqual(self.checkpoint.read_bytes(), before)
                    self.capture(boundary + '-interrupted')
                    self.assertEqual(self.run_worker()['result']['status'], 'ready')
                    self.assert_caught_up()
                    self.capture(boundary + '-recovered')
                finally:
                    self.home, self.source, self.store, self.checkpoint, self.events = previous

    @unittest.skipUnless(os.name == 'posix', 'native SIGKILL proof is POSIX-specific')
    def test_sigkill_releases_lock_and_new_process_consumes_new_arrival(self):
        before = self.seed()
        self.append('pending')
        child = self.pause()
        self.assert_facts(self.events)
        self.assertEqual(self.checkpoint.read_bytes(), before)
        child.kill()
        child.communicate(timeout=5)
        self.assertEqual(child.returncode, -signal.SIGKILL)
        self.trace.append({'mode': 'owned_child_sigkill', 'exit_code': child.returncode})
        self.append('after-process-death')
        self.assertEqual(self.run_worker()['result']['status'], 'ready')
        self.assert_caught_up()
        self.capture('caught-up')

    def test_half_line_after_process_loss_is_not_skipped(self):
        self.append('complete')
        complete_size = self.source.stat().st_size
        event = audit_event('completed-after-restart')
        encoded = json.dumps(event) + '\n'
        split = len(encoded) // 2
        with self.source.open('a') as output:
            output.write(encoded[:split])
        self.run_worker('after_cursor', expected=73)
        self.assertEqual(json.loads(self.checkpoint.read_bytes())['offset'], complete_size)
        self.assert_facts(self.events)
        self.assertEqual(self.run_worker()['result']['status'], 'degraded')
        with self.source.open('a') as output:
            output.write(encoded[split:])
        self.events.append(event)
        self.assertEqual(self.run_worker()['result']['status'], 'ready')
        self.assert_caught_up()
        self.capture('caught-up')

    def test_changed_committed_prefix_after_exit_preserves_facts_and_cursor(self):
        checkpoint = self.seed()
        self.append('new')
        self.run_worker('before_cursor', expected=73)
        original_facts = self.store.read_bytes()
        self.source.write_bytes(self.source.read_bytes().replace(b'codex', b'other', 1))
        result = self.run_worker()['result']
        self.assertEqual(result['status'], 'degraded')
        self.assertEqual(self.checkpoint.read_bytes(), checkpoint)
        self.assertEqual(self.store.read_bytes(), original_facts)
        self.capture('prefix-rejected')

    def test_actual_competing_cursor_commit_is_not_overwritten(self):
        self.seed()
        self.append('second')
        self.append('third')
        child = self.pause()
        self.assert_facts(self.events)
        winner = self.run_worker('advance_cursor')
        self.assertNotEqual(winner['pid'], child.pid)
        winning_bytes = self.checkpoint.read_bytes()
        self.assertLess(winner['offset'], self.source.stat().st_size)
        stdout, stderr = child.communicate('x', timeout=10)
        self.assertEqual(child.returncode, 0, stderr)
        self.assertEqual(json.loads(stdout)['result']['status'], 'degraded')
        self.assertEqual(self.checkpoint.read_bytes(), winning_bytes)
        self.capture('winner-preserved')
        self.assertEqual(self.run_worker()['result']['status'], 'ready')
        self.assert_caught_up()
        self.capture('caught-up')

    def test_life_cycle_cli_recovers_the_same_durable_consumer(self):
        maintenance = load_kb('experience_maintenance')
        health = load_kb('life_health')
        queued = maintenance.record_run_retrospective(
            self.home,
            task_id='task-life-recovery',
            run_id='run-life-recovery',
            project_id='proj-life-recovery',
            session_id='sess-life-recovery',
            task_instance_id='inst-life-recovery',
            occurred_at='2026-11-11T00:00:00+00:00',
            status='success',
            returncode=0,
            stop_reason='completed',
            report_passed=True,
            quiescent=True,
            findings_count=0,
            open_effects=0,
            evidence_sha256={'terminal': 'a' * 64},
        )
        self.assertEqual(queued['status'], 'queued', queued)
        observer = health.observer()
        obs = observer.facts(hook='fixture', stage='runtime', payload={'call_id': 'life-1'}, code=1, kind='nonzero_exit')
        self.assertTrue(observer.record(obs, self.home))

        native_home = self.home / 'native-home'
        native_home.mkdir()
        environment = {
            **os.environ,
            'PYTHONDONTWRITEBYTECODE': '1',
            'SULDE_TEST_MODE': '1',
            'SULDE_KB_HOME': str(self.home),
            'SULDE_HOME': str(self.home / 'sulde'),
            'HOME': str(native_home),
            'CODEX_HOME': str(native_home / '.codex'),
            'CLAUDE_CONFIG_DIR': str(native_home / '.claude'),
            'SULDE_ENGINEERING_ROOTS': '[]',
        }
        result = subprocess.run(
            [sys.executable, '-B', str(ROOT / 'scripts/kb/life-cycle.py'), '--run'],
            capture_output=True, text=True, encoding='utf-8', errors='replace',
            timeout=30, env=environment, cwd=ROOT,
        )
        self.assertIn(result.returncode, (0, 1), result.stderr)
        state = json.loads((self.home / 'life/state.json').read_bytes())
        # An empty isolated deployment may be semantically degraded. The actual
        # maintenance inbox merge and problem-ledger drain are verified here.
        self.assertEqual(state['experience_maintenance']['merged'], 1, state)
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['experience_id'], queued['experience_id'])
        self.assertEqual(list((self.home / 'experience/inbox').glob('*.json')), [])
        with closing(sqlite3.connect(self.home / 'life/problems/ledger.sqlite3')) as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM processed').fetchone()[0], 1)
        self.capture('cli-recovered')


if __name__ == '__main__':
    if sys.argv[1:2] == ['--worker']:
        worker(Path(sys.argv[2]), sys.argv[3])
    else:
        unittest.main()
