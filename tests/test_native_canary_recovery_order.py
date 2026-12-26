"""Candidate regressions: actual request/RPC handlers with gated I/O boundaries."""
import io
import json
import threading
import time
from types import SimpleNamespace
import unittest

from tests import test_native_canary_turns as fixtures


class NativeCanaryRecoveryOrderTests(unittest.TestCase):
    def host(self):
        fixture = fixtures.NativeCanaryTurnTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        host = fixture.host()
        host.session = 'fixture-session'
        host.deadline = time.monotonic() + 90
        host.advice_delivery = []
        host._http_started = False
        return host

    def cleanup(self, *, before_ack=False, foreign=False, matching=True):
        host = self.host()
        boundary = fixtures.ConfigBoundary(host)
        boundary.path.write_text('# owned configuration boundary\n')
        completed = {'method': 'turn/completed', 'params': {'threadId': host.session,
            'turn': {'id': 'turn-1', 'status': 'completed'}}}

        def send(request):
            if request['method'] == 'turn/interrupt':
                if before_ack:
                    host.messages.put(completed)
                host.messages.put({'id': request['id'], 'result': {}})
                if foreign:
                    for session, turn in ((host.session, 'other-turn'), ('other-session', 'turn-1')):
                        host.messages.put({'method': 'turn/completed', 'params': {'threadId': session,
                            'turn': {'id': turn, 'status': 'completed'}}})
                if not before_ack and matching:
                    host.messages.put(completed)
            else:
                result = boundary.call(request['method'], request['params'])
                host.messages.put({'id': request['id'], 'result': result})

        host.send = send
        host._prepare_config([])
        host._active_turn = 'turn-1'
        original = RuntimeError('original turn failure')
        host._cleanup(SimpleNamespace(server_close=lambda: None), SimpleNamespace(ident=None), original)
        if not matching:
            self.assertEqual(host._active_turn, 'turn-1')
            self.assertIsNotNone(host._owned_config)
            self.assertIn('projects', boundary.raw)
            self.assertTrue(host.cleanup_errors)
            return
        self.assertIsNone(host._active_turn)
        self.assertIsNone(host._owned_config)
        self.assertNotIn('projects', boundary.raw)
        self.assertEqual(boundary.raw['marketplaces'], {'source': 'old'})
        self.assertEqual(host.cleanup_errors, [])
        self.assertTrue(host.messages.empty(), 'matching completion was left unread after a foreign event')

    def test_a_matching_completion_after_interrupt_ack_control(self):
        self.cleanup()

    def test_b_matching_completion_before_interrupt_ack_restores_owned_configuration(self):
        self.cleanup(before_ack=True)

    def test_c_other_session_or_turn_does_not_finish_current_writer(self):
        self.cleanup(foreign=True, matching=False)

    def test_d_late_body_cannot_consume_the_following_sequence(self):
        host = self.host()
        handler = host.response_handler()
        entered, release = threading.Event(), threading.Event()
        raw = json.dumps({'tools': [{'name': 'exec_command'}]}).encode()

        class DelayedBody:
            def read(self, _size):
                entered.set()
                if not release.wait(2):
                    raise TimeoutError('bounded request reader')
                return raw

        def request(reader):
            value = object.__new__(handler)
            value.headers = {'Content-Length': str(len(raw))}
            value.rfile, value.wfile = reader, io.BytesIO()
            value.path, value.statuses = '/v1/responses', []
            value.send_response = lambda status, *_args: value.statuses.append(status)
            value.send_error = lambda status, *_args: value.statuses.append(status)
            value.send_header = lambda *_args: None
            value.end_headers = lambda: None
            return value

        old = request(DelayedBody())
        worker = threading.Thread(target=old.do_POST)
        try:
            with self.assertRaisesRegex(RuntimeError, 'old sequence aborted'):
                with host.provider_sequence(['old-command']):
                    worker.start()
                    self.assertTrue(entered.wait(2))
                    raise RuntimeError('old sequence aborted')
            with host.provider_sequence(['new-command']):
                release.set()
                worker.join(2)
                self.assertFalse(worker.is_alive())
                self.assertGreaterEqual(old.statuses[0], 400)
                self.assertEqual(host.calls, [])
                self.assertEqual(host._provider_index, 0)
                first = request(io.BytesIO(raw))
                first.do_POST()
                request(io.BytesIO(raw)).do_POST()
                self.assertIn(b'new-command', first.wfile.getvalue())
                self.assertEqual(host.last_call_ids, ('candidate_native_1',))
                self.assertEqual(host._provider_index, 2)
        finally:
            release.set()
            if worker.ident is not None:
                worker.join(2)
            self.assertFalse(worker.is_alive())

    def test_e_completion_before_start_ack_is_consumed_once(self):
        host = self.host()

        def send(request):
            self.assertEqual(request['method'], 'turn/start')
            host.messages.put({'method': 'turn/completed', 'params': {'threadId': host.session,
                'turn': {'id': 'early-turn', 'status': 'completed'}}})
            host.messages.put({'id': request['id'], 'result': {'turn': {'id': 'early-turn'}}})
            # Only the native RPC boundary is substituted in this ordering test.
            host.calls.extend(['tool', 'done'])

        host.send = send
        self.assertEqual(host.execute(['bounded command']), [])
        self.assertIsNone(host._active_turn)
        self.assertEqual(host._completed_turns, {})


if __name__ == '__main__':
    unittest.main()
